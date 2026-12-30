"""SHA-pinned verification receipt store, grading normalization, and CLI helpers.

Stdlib-only: runtime hooks (`STATE`, `CONFIG`, `verify_grade`, `lifestage`,
`local_gates`, `microtick`, `diag`, `verifications`) are injected by callers
such as `scripts/greenlight.py`.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

VERIFY_MAX_ROUNDS = 3
SIGNOFF_GAP_RE = re.compile(r"sign[- ]?off|maintainer|owner'?s|user'?s (ok|approval|review)|approv", re.I)
_GRADE_LISTS: tuple[str, ...] = (
    "gates", "required_gates", "required_scenarios", "defects",
    "unproven", "screenshots", "scenarios", "comparisons",
)
_GRADE_COPY_KEYS: tuple[str, ...] = (
    "average", "min_score", "lowest_dim", "computed_verdict",
    "failed_gates", "infrastructure_gates", "below_floor", "missing_dims", "missing_gates",
    "thresholds", "reason", "required_scenarios", "failed_scenarios",
    "missing_scenarios",
)


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, indent=1))
    os.replace(tmp, path)


def verify_phase(verdict: Any, stale: bool, rnd: int, rec: dict[str, Any] | None = None) -> str:
    """Where the builder <-> verifier loop stands: pass, verify, fix, or escalated."""
    if verdict == "uncertain" and ((rec or {}).get("fs_triage") or {}).get("provable"):
        return "verify" if stale else "fix"
    if verdict == "pass":
        return "verify" if stale else "pass"
    if verdict == "uncertain":
        return "verify" if stale and rnd < VERIFY_MAX_ROUNDS else "escalated"
    if verdict == "fail":
        return "escalated" if rnd >= VERIFY_MAX_ROUNDS else "verify" if stale else "fix"
    return "verify"


def _round_of(rec: dict[str, Any]) -> int:
    try:
        return int(rec.get("round") or 0)
    except (TypeError, ValueError, OverflowError):  # a receipt edited by hand
        return 0


def verify_status(
    project: Any,
    iid: Any,
    head_sha: Any,
    workspace: Any = None,
    *,
    verifications_fn: Any,
    lifestage_mod: Any = None,
    verify_grade_mod: Any = None,
) -> dict[str, Any] | None:
    """The MR's verification at `head_sha`, or None if never verified."""
    rec = verifications_fn().get(f"{project}#{iid}")
    if not rec or not isinstance(rec, dict):
        return None
    if rec.get("sha") is not None and not isinstance(rec["sha"], str):  # it names no commit, so it proves none
        return None
    sha, rnd = rec.get("sha"), _round_of(rec)
    stale = bool(head_sha and sha and not (head_sha.startswith(sha) or sha.startswith(head_sha)))
    out = {**rec, "stale": stale, "phase": verify_phase(rec.get("verdict"), stale, rnd, rec), "max_rounds": VERIFY_MAX_ROUNDS}
    if workspace and out["phase"] == "pass" and lifestage_mod is not None and verify_grade_mod is not None:
        pins = (lifestage_mod.scenarios_for(workspace) or {}).get("items", ())
        proven_at = (rec.get("carried") or {}).get("from") or sha
        if pins and any(verify_grade_mod.scenario_outcomes(pins, rec.get("scenarios"), proven_at)):
            out.update(phase="verify", pins_changed=True)
    if out["phase"] == "fix" and (fs := rec.get("fs_triage") or {}).get("provable"):
        out["unproven"] = fs["provable"]
    return out


def fs_acceptable(rec: dict[str, Any]) -> bool:
    """True when full send may accept an uncertain verdict as a pass."""
    return (rec.get("grade") or {}).get("clean") is True and not any(
        SIGNOFF_GAP_RE.search(str(u)) for u in rec.get("unproven") or ()
    )


def verify_drop(key: str, *, state: Path, verifications_fn: Any) -> None:
    """Forget the verify receipt for `project#iid`."""
    f = state / "verify.json"
    if not key:
        return
    with (state / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications_fn()
        if vs.pop(key, None) is None:
            return
        _atomic_write_json(f, vs)


MERGED_KEEP = 200  # ponytail: newest rows only, cleared ones too (the page alone knows which); page the list if that ever drops one still wanted


def merged_save(row: dict[str, Any], merged_ms: Any, repo: str = "", *, state: Path, verifications_fn: Any) -> bool:
    """Keep a merged change's row, shaped like the board's, once its workspace goes: Runway lists it until the user clears it.
    `merged_ms` is cleanup's own look at the forge: the saved row can still say it's open. `repo` is the worktree listing's name for
    its repository, which a window's project filter goes by (`last.json` has only the forge's path)."""
    mr = row.get("mr") or {}
    if mr.get("role") == "review" or not (row.get("project") and mr.get("iid")):
        return False
    key = f"{row['project']}#{mr['iid']}"
    v = verify_status(row["project"], mr["iid"], mr.get("sha"), verifications_fn=verifications_fn)
    rec: dict[str, Any] = {
        **{k: row[k] for k in ("name", "path", "project") if row.get(k)},
        **({"repo": repo} if repo else {}),
        "goal": str(row.get("goal") or "")[:300],
        "state": "done",
        "mr": {**{k: mr[k] for k in ("iid", "ref", "forge", "web_url", "title", "pipeline", "approvals", "merged_at") if mr.get(k)}, "state": "merged"},
    }
    if merged_ms:
        rec["mr"]["merged_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(merged_ms / 1000))
    if v:
        rec["mr"]["verify"] = {
            "phase": v["phase"],  # a pass on an earlier commit isn't one on what merged
            **{k: v[k] for k in ("verdict", "accepted", "scores", "quality", "gates") if v.get(k)},
            "unproven": [str(u)[:200] for u in (v.get("unproven") or ())[:5]],
        }
    f = state / "merged.json"
    with (state / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = {f"{r.get('project')}#{(r.get('mr') or {}).get('iid')}": r for r in merged_rows(state=state)}
        was = old.pop(key, None)
        if was and not v and (was.get("mr") or {}).get("verify"):  # its second workspace: the first one's cleanup took the receipt
            rec["mr"]["verify"] = was["mr"]["verify"]
        rows = list(old.values())
        rows = sorted([rec, *rows], key=lambda r: str((r.get("mr") or {}).get("merged_at") or ""), reverse=True)
        _atomic_write_json(f, {"rows": rows[:MERGED_KEEP]})
    return True


def merged_rows(*, state: Path) -> list[dict[str, Any]]:
    """The merged changes whose workspaces are gone, newest first ([] when none, or unreadable)."""
    try:
        rows = json.loads((state / "merged.json").read_text())["rows"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []


def verify_triage(
    project: Any,
    iid: Any,
    sha: str,
    provable: Any,
    rig_only: Any = None,
    *,
    state: Path,
    verifications_fn: Any,
) -> dict[str, Any] | None:
    """Full send's triage of an uncertain verdict at `sha`."""
    key, f = f"{project}#{iid}", state / "verify.json"
    with (state / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications_fn()
        rec = vs.get(key)
        if not rec or rec.get("verdict") != "uncertain" or rec.get("sha") != sha or rec.get("fs_triage") or rec.get("fs_sent_back"):
            return None
        if (rec.get("grade") or {}).get("infrastructure_gates"):
            return None
        rec["fs_triage"] = {"sha": sha, "provable": [u for u in provable if isinstance(u, str) and u.strip()], "ts": int(time.time())}
        gaps = {u for u in rec.get("unproven") or () if isinstance(u, str) and u.strip()}
        if not rec["fs_triage"]["provable"] and gaps <= set(rig_only or ()) and fs_acceptable(rec):
            rec["accepted"] = {"by": "fullsend", "ts": int(time.time()), "was": "uncertain", "gaps": list(rec.get("unproven") or [])}
            rec["verdict"] = "pass"
        _atomic_write_json(f, vs)
    return rec


def verify_answer(
    project: Any,
    iid: Any,
    sha: str,
    act: str,
    by: str,
    *,
    state: Path,
    verifications_fn: Any,
) -> bool:
    """Record a user or full-send answer (`accept`, `fix`, or `verify`) to an escalated verdict."""
    key, f = f"{project}#{iid}", state / "verify.json"
    with (state / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = verifications_fn()
        rec = vs.get(key)
        if not rec or rec.get("sha") != sha or rec.get("verdict") not in ("fail", "uncertain"):
            return False
        if (act == "accept" or act == "fix" and rec["verdict"] == "uncertain") and (rec.get("grade") or {}).get("infrastructure_gates"):
            return False
        if act == "accept":
            rec["accepted"] = {"by": by, "ts": int(time.time()), "was": rec["verdict"], "gaps": list(rec.get("unproven") or [])}
            rec["verdict"] = "pass"
        else:
            rec["rounds_reset"] = {"by": by, "ts": int(time.time()), "from": rec.get("round")}
            rec["round"] = 0
            if act == "fix" and rec["verdict"] == "uncertain":
                rec["fs_triage"] = {
                    "sha": sha,
                    "provable": [u for u in rec.get("unproven") or () if isinstance(u, str) and u.strip()],
                    "ts": int(time.time()),
                }
        _atomic_write_json(f, vs)
    return True


def verify_html(project: Any, iid: Any, rec: dict[str, Any], *, state: Path, verify_grade_mod: Any) -> str:
    """Render a standalone HTML evidence dossier for one verification run and return its path."""
    slug = re.sub(r"[^\w.-]+", "_", f"{project}-{iid}")
    out = state / "verify" / f"{slug}.html"
    return verify_grade_mod.render_dossier_html(project, iid, rec, out, max_rounds=VERIFY_MAX_ROUNDS)


def emit_verify_diag(project: Any, iid: Any, rec: dict[str, Any], *, diag_mod: Any) -> None:
    """Emit a privacy-safe verification metric event."""
    raw_grade = rec.get("grade")
    grade: dict[str, Any] = raw_grade if isinstance(raw_grade, dict) else {}
    gates = rec.get("gates") or grade.get("gates") or []
    fields: dict[str, Any] = {
        "mr_h": diag_mod.h(f"{project}#{iid}"),
        "repo_h": diag_mod.h(project),
        "verdict": rec.get("verdict") or "unknown",
        "round": _round_of(rec),
        "defects": len(rec.get("defects") or []),
        "unproven": len(rec.get("unproven") or []),
        "gates_ok": sum(1 for g in gates if isinstance(g, dict) and g.get("ok")),
        "gates_failed": sum(1 for g in gates if isinstance(g, dict) and not g.get("ok")),
    }
    if isinstance(grade.get("average"), int | float):
        fields["score"] = float(grade["average"])
    if isinstance(grade.get("min_score"), int | float):
        fields["min_score"] = float(grade["min_score"])
    for key, src in (("tier", rec), ("runner", rec), ("provider", grade)):
        if src.get(key):
            fields[key] = str(src[key])
    diag_mod.event("verify", **fields)


def waivable(defects: Any, unproven: Any, *, config: dict[str, Any], verify_grade_mod: Any) -> list[Any]:
    """Return `unproven` gaps when no blocking defects exist and every gap matches `verify.waivers`."""
    raw_v = config.get("verify")
    v: dict[str, Any] = raw_v if isinstance(raw_v, dict) else {}
    w = v.get("waivers")
    pats = [p for p in w if isinstance(p, str) and p] if isinstance(w, list) else []
    if verify_grade_mod.blocking_defects(defects) or not unproven or not pats:
        return []
    try:
        return list(unproven) if all(any(re.search(p, u, re.I) for p in pats) for u in unproven) else []
    except re.error:
        return []


def note_line(x: Any) -> str:
    """Normalize a defect or unproven gap (string or structured dict) to one line."""
    if not isinstance(x, dict):
        return str(x or "").strip()
    f = {k: v.strip() if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
         for k, v in x.items() if v not in (None, [], {})}
    f = {k: v for k, v in f.items() if v}
    sev = f.pop("severity", None) or f.pop("sev", None)
    where = f.pop("location", None) or f.pop("file", None)
    body = next((f.pop(k) for k in ("description", "summary", "problem", "title", "what") if k in f), None)
    if body is None and f:
        body, f = json.dumps({k: x[k] for k in f}, sort_keys=True, ensure_ascii=False), {}
    return " ".join(p for p in (sev and f"{sev}:", body, where and f"({where})", *(f"— {k}: {v}" for k, v in f.items())) if p)


def _grade_verify_rec(
    verdict: str,
    defs: list[str],
    unp: list[str],
    grading: dict[str, Any],
    provider: str,
    *,
    graded: bool,
    verify_grade_mod: Any,
    waivable_fn: Any,
) -> tuple[dict[str, Any] | None, str, bool, list[Any]]:
    grade = None
    final_verdict = verdict
    if graded:
        grade = verify_grade_mod.evaluate_grade(unproven=unp, requested_verdict=verdict, **grading)
        if provider:
            grade["provider"] = str(provider)
        final_verdict = grade["verdict"]
    clean = graded and final_verdict == "uncertain" and verify_grade_mod.evaluate_grade(
        unproven=(), requested_verdict="auto", **grading
    )["verdict"] == "pass"
    waived = waivable_fn(defs, unp) if final_verdict == "uncertain" else []
    if waived and clean:
        final_verdict = "pass"
        if grade:
            grade["reason"] = "pass: every unproven gap matches a waiver (config verify.waivers)"
    else:
        waived = []
    return grade, final_verdict, clean, waived


def _attach_grade_fields(rec: dict[str, Any], grade: dict[str, Any], clean: bool) -> None:
    rec["grade"] = {k: grade[k] for k in _GRADE_COPY_KEYS if k in grade}
    if grade.get("provider"):
        rec["grade"]["provider"] = grade["provider"]
    if clean:
        rec["grade"]["clean"] = True
    if grade.get("scores"):
        rec["scores"] = grade["scores"]
    if grade.get("gates"):
        rec["gates"] = grade["gates"]


def _attach_verify_extras(
    rec: dict[str, Any],
    *,
    shots: list[str],
    waived: list[Any],
    tier: Any,
    runner: Any,
    scenarios: Any,
    revision_verified: bool,
    telemetry: Any,
    comparisons: Any,
) -> None:
    if shots:
        rec["screenshots"] = shots
    if waived:
        rec["waived"] = waived
    if tier:
        rec["tier"] = str(tier)
    if runner:
        rec["runner"] = str(runner)
    if scenarios:
        rec["scenarios"] = list(scenarios)
    if not revision_verified:
        rec["revision_verified"] = False
    if telemetry:
        rec["telemetry"] = dict(telemetry)
    if comparisons:
        rec["comparisons"] = list(comparisons)


def build_verify_rec(
    verdict: str,
    prev: dict[str, Any],
    sha: str,
    summary: str,
    evidence: str,
    defects: Any,
    unproven: Any,
    screenshots: Any,
    scores: Any,
    gates: Any,
    tier: Any,
    runner: Any,
    scenarios: Any,
    telemetry: Any,
    comparisons: Any,
    provider: Any,
    *,
    config: dict[str, Any],
    verify_grade_mod: Any,
    waivable_fn: Any,
    required_gates: Any = None,
    docs_fasttrack: bool | str = False,
    required_scenarios: Any = (),
    revision_verified: bool = True,
) -> dict[str, Any]:
    """Build a normalized verification receipt."""
    defs = [t for d in defects if (t := note_line(d))]
    unp = [t for u in unproven if (t := note_line(u))]
    shots = [s.strip() for s in screenshots if s and s.strip()]
    graded = bool(scores or gates or required_scenarios or scenarios or verdict in ("auto", "pass"))
    grading = {
        "scores": scores, "gates": gates, "defects": defs, "tier": tier, "config": config, "strict_unproven": True,
        "required_gates": required_gates, "docs_fasttrack": docs_fasttrack,
        "required_scenarios": required_scenarios, "scenarios": scenarios, "sha": sha, "revision_verified": revision_verified,
    }
    grade, final_verdict, clean, waived = _grade_verify_rec(
        verdict, defs, unp, grading, str(provider or ""),
        graded=graded, verify_grade_mod=verify_grade_mod, waivable_fn=waivable_fn,
    )
    last = _round_of(prev) if prev.get("verdict") in ("fail", "uncertain") else 0
    rnd = 0 if final_verdict == "pass" else last if last and prev.get("sha") == (sha or "") else last + 1
    sum_text = summary.strip() or (grade["reason"] if grade else "")
    rec: dict[str, Any] = {
        "sha": sha or "", "verdict": final_verdict, "round": rnd, "ts": int(time.time()),
        "summary": sum_text, "evidence": evidence.strip(), "defects": defs, "unproven": unp,
    }
    if final_verdict != "pass" and ((prev.get("fs_triage") or {}).get("provable") or prev.get("fs_sent_back")):
        rec["fs_sent_back"] = True
    if grade:
        _attach_grade_fields(rec, grade, clean)
    _attach_verify_extras(
        rec, shots=shots, waived=waived, tier=tier, runner=runner,
        scenarios=scenarios, revision_verified=revision_verified, telemetry=telemetry, comparisons=comparisons,
    )
    return rec


def mr_row(project: Any, iid: Any, path: Any = None, *, state: Path) -> dict[str, Any]:
    """`last.json`'s row for `project#iid` that has a worktree path, `path`'s own first (`{}` when none)."""
    try:
        data = json.loads((state / "last.json").read_text())
    except (OSError, ValueError):
        return {}
    found = [row for row in data.get("rows") or () if isinstance(row, dict)
             and row.get("project") == project and str((row.get("mr") or {}).get("iid")) == str(iid) and row.get("path")]
    return next((row for row in found if row["path"] == path), found[0] if found else {})


def workspace_path_for_mr(project: Any, iid: Any, workspace: Any = "", *, state: Path) -> str:
    """Resolve the local worktree path for `project#iid`."""
    if workspace and str(workspace).strip():
        return str(workspace).strip()
    return str(mr_row(project, iid, state=state).get("path") or "")


def trigger_verify_microtick(
    project: Any,
    iid: Any,
    workspace: str = "",
    spawn: bool = True,
    reason: str = "verify",
    *,
    state: Path,
    microtick_mod: Any,
    diag_mod: Any,
    microtick_script: Path,
) -> bool:
    """Queue an immediate non-blocking microtick after recording a verification verdict."""
    ws_path = workspace_path_for_mr(project, iid, workspace, state=state)
    if not ws_path:
        return False
    try:
        if microtick_mod.config().get(reason) is False:
            return False
        rec = microtick_mod.enqueue(ws_path, reason=reason, blocking=False, immediate=True)
        if not rec:
            return False
        if not spawn or os.environ.get("GREENLIGHT_NO_MICROTICK") or os.environ.get("PYTEST_CURRENT_TEST"):
            status = "off"
        elif microtick_mod.orchestrator_busy():
            status = "busy"
        else:
            subprocess.Popen(
                [sys.executable, str(microtick_script), "drain"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            status = "started"
        diag_mod.event("microtick", op="spawn", reason=reason, status=status)
        return True
    except Exception:  # noqa: BLE001 - microtick is best-effort and never blocks verify_record
        return False


def verification_pins(project: Any, iid: Any, workspace: str, *, state: Path, lifestage_mod: Any) -> list[Any]:
    row = mr_row(project, iid, state=state)
    candidates: list[dict[str, Any]] = [row]
    if workspace:
        candidates.append({"path": workspace})
    return [name for r in candidates for name in (lifestage_mod.scenarios_for(r) or {}).get("items", ())]


def verify_record(
    project: Any,
    iid: Any,
    verdict: str,
    *,
    gl: Any,
    sha: str = "",
    summary: str = "",
    evidence: str = "",
    defects: Any = (),
    unproven: Any = (),
    screenshots: Any = (),
    scores: Any = None,
    gates: Any = None,
    tier: str = "",
    runner: str = "",
    scenarios: Any = (),
    telemetry: Any = None,
    comparisons: Any = (),
    provider: str = "",
    workspace: str = "",
    trigger_microtick: bool = True,
    required_gates: Any = None,
    docs_fasttrack: bool | str = False,
    required_scenarios: Any = (),
    revision_verified: bool = True,
    quality: Any = (),
) -> dict[str, Any] | None:
    """Record a verifier's verdict on `project#iid` at `sha`."""
    if verdict not in ("pass", "fail", "uncertain", "auto", "reset"):
        raise ValueError(f"bad verdict {verdict!r}: expected pass, fail, uncertain, auto or reset")
    key, f = f"{project}#{iid}", gl.STATE / "verify.json"
    gl._ensure_state_dir()
    with (gl.STATE / "verify.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        vs = gl.verifications()
        if f.exists() and not vs and f.read_text().strip() not in ("", "{}"):
            raise ValueError(f"{f} is unreadable: fix or move it, then record again")
        prev, rec = vs.pop(key, None), None
        prev = prev if isinstance(prev, dict) else {}
        if verdict != "reset":
            pins = [*(required_scenarios or ()), *gl._verification_pins(project, iid, workspace)]
            rec = gl._build_verify_rec(
                verdict, prev, sha, summary, evidence, defects, unproven, screenshots,
                scores, gates, tier, runner, scenarios, telemetry, comparisons, provider,
                required_gates=required_gates, docs_fasttrack=docs_fasttrack,
                required_scenarios=pins, revision_verified=revision_verified,
            )
            if quality:
                rec["quality"] = quality
            rec["evidence"] = rec["evidence"] or gl.verify_html(project, iid, rec)
            rec["checked"] = [
                c for c in [[prev.get("sha"), prev.get("ts") or 0], *(prev.get("checked") or [])]
                if c[0] and c[0] != rec["sha"]
            ][:10]
            vs[key] = rec
        _atomic_write_json(f, vs)
    if rec:
        gl._emit_verify_diag(project, iid, rec)
        if provider not in ("docs-fasttrack", "tests-fasttrack"):  # the orchestrator logs its own
            gl._log_verdict(project, iid, rec)
        if trigger_microtick:
            gl._trigger_verify_microtick(project, iid, workspace=workspace)
    return rec


def load_grade_file(path_str: str) -> dict[str, Any]:
    if not path_str:
        return {}
    data = json.loads(Path(path_str).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"grade file must contain a JSON object: {path_str}")
    return data


def load_grade_files(paths: Any, *, verify_grade_mod: Any) -> dict[str, Any]:
    """Merge multiple grade/evidence JSON files into one."""
    out: dict[str, Any] = {}
    files = [load_grade_file(p) for p in paths if p]
    for data in files:
        if len(files) > 1 and not verify_grade_mod.producer_profile(data.get("required_gates"), str(data.get("tier") or "")):
            data = {**data, "required_gates": [*verify_grade_mod.tier_gates(str(data.get("tier") or "")), *(data.get("required_gates") or ())]}
        for k, v in data.items():
            if k in _GRADE_LISTS and isinstance(v, list):
                out[k] = [*(out.get(k) or ()), *v]
            elif k == "revision_verified" and v is not True:
                out[k] = False
            elif k == "tier":
                out[k] = verify_grade_mod.stricter_tier(out.get(k), v)
            elif k == "sha" and v is not None and str(v).strip():
                out["shas"] = [*(out.get("shas") or ()), str(v).strip().lower()]
            elif v and not out.get(k):
                out[k] = v
    return out


def repo_root(path: str) -> str:
    """Return the top of the git checkout holding `path`, or empty string."""
    try:
        p = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


def checkout_at(path: str, sha: str) -> bool:
    """True when `path` is checked out at `sha` with no tracked modifications."""
    try:
        head = subprocess.run(["git", "-C", path, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = subprocess.run(["git", "-C", path, "status", "--porcelain", "--untracked-files=no"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(head) and head.startswith(sha) and dirty.returncode == 0 and not dirty.stdout.strip()


def diff_files(path: str, target: Any, sha: str, *, local_gates_mod: Any) -> list[str]:
    """Files `sha` changes against its target's merge base in `path`."""
    base = local_gates_mod.base_ref(path, target or None)
    if not base:
        return []
    try:
        p = subprocess.run(
            ["git", "-C", path, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", f"{base}...{sha}"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [f for f in p.stdout.splitlines() if f.strip()] if p.returncode == 0 else []


def diff_plan(
    project: Any,
    iid: Any,
    sha: str,
    workspace: str = "",
    *,
    state: Path,
    verify_grade_mod: Any,
    local_gates_mod: Any,
) -> dict[str, Any]:
    """Classify the verified commit's diff against its MR target."""
    if not sha:
        return {}
    row = mr_row(project, iid, state=state)
    tries = (str(workspace or "").strip(), str(row.get("path") or ""), os.getcwd())
    roots = [r for r in dict.fromkeys(repo_root(p) for p in tries if p and os.path.isdir(p)) if r]
    files: list[str] = next(
        (f for f in (diff_files(r, (row.get("mr") or {}).get("target_branch"), sha, local_gates_mod=local_gates_mod) for r in roots) if f),
        [],
    )
    if not files:
        return {}
    at_sha = next((r for r in roots if checkout_at(r, sha)), "")
    targets = verify_grade_mod.repo_make_targets(at_sha) if at_sha else verify_grade_mod.MAKE_TARGETS
    return {**verify_grade_mod.classify_diff(files), "make_targets": sorted(targets)}


def verify_tier_and_gates(a: Any, gf: dict[str, Any], *, diff_plan_fn: Any, verify_grade_mod: Any) -> tuple[str, list[str] | None]:
    """Compute `(tier, required_gates)` for a CLI verdict."""
    claimed = a.tier or str(gf.get("tier") or "")
    declared = list(gf.get("required_gates") or ())
    plan = diff_plan_fn(a.project, a.iid, a.sha, a.workspace)
    tier = verify_grade_mod.stricter_tier(plan.get("tier"), claimed)
    plan_gates = [*(plan.get("required_gates") or ()), *(verify_grade_mod.tier_gates(claimed) if plan and claimed != tier else ())]
    use_repo_targets = bool(plan) and (
        verify_grade_mod.producer_profile(declared, tier)
        or plan.get("tier") == "code"
    )
    if use_repo_targets:
        plan_gates = [x for x in plan_gates if x in plan["make_targets"]]
        # a gate that ran counts whatever make has: a repo's own Local Check may be called `lint` too
        ran = {g.get("name") for g in gf.get("gates") or () if isinstance(g, dict)}
        declared = [x for x in declared if x not in verify_grade_mod.MAKE_TARGETS or x in plan["make_targets"] or x in ran]
    return tier, list(dict.fromkeys([*plan_gates, *declared])) or None


def _build_verify_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="greenlight.py verify", description="Record a verifier's verdict on an MR's head commit.")
    ap.add_argument("project")
    ap.add_argument("iid")
    ap.add_argument("verdict", choices=("pass", "fail", "uncertain", "auto", "reset"))
    ap.add_argument("--sha", default="", help="the commit it verified (the MR's head)")
    ap.add_argument("--summary", default="", help="the verdict in one line")
    ap.add_argument("--evidence", default="", help="a report of the run (path or URL); default: an HTML dossier written for it")
    ap.add_argument("--defect", action="append", default=[], help="a defect found (repeatable)")
    ap.add_argument("--unproven", action="append", default=[], help="something it could not prove (repeatable)")
    ap.add_argument("--screenshot", action="append", default=[], help="a screenshot image path to embed in the HTML dossier (repeatable)")
    ap.add_argument("--score", action="append", default=[], help="rubric score <dim>=<1..5>[:<note>] (repeatable)")
    ap.add_argument("--quality", action="append", default=[],
                    help="what was checked of one quality: <area>=full|part|none:<how, or why not> (repeatable)")
    ap.add_argument("--grade-file", action="append", default=[],
                    help="JSON grade/evidence report from tryout.py, web_env.py or verify_grade.py (repeatable: joined)")
    ap.add_argument("--tier", default="", help="verification tier (python|web|ios|swift|macos|full|docs)")
    ap.add_argument("--runner", default="", help="where the try-out ran (local|mini|...)")
    ap.add_argument("--workspace", default="", help="local worktree path to advance immediately via microtick")
    return ap


# What a change is held to beyond its goal: the review and the try-out each check these, and the verifier records how far (`--quality`).
# Coverage, not a grade: a problem found is a defect and blocks, a part or none is a gap Runway shows on the merged change.
QUALITY = ("bugs", "reliability", "security", "speed", "design", "clean_code", "ux")


def parse_quality(raw: Any) -> dict[str, dict[str, str]]:
    """`["speed=part:timed one list", ...]` as `{"speed": {"state": "part", "note": "timed one list"}}`."""
    out: dict[str, dict[str, str]] = {}
    for item in raw or ():
        area, _, rest = str(item).partition("=")
        state, _, note = rest.partition(":")
        area, state, note = area.strip(), state.strip(), " ".join(note.split())[:240]
        if area not in QUALITY or state not in ("full", "part", "none"):
            raise ValueError(f"bad --quality {item!r}: expected <area>=full|part|none:<note>, an area being one of {', '.join(QUALITY)}")
        if not note:
            raise ValueError(f"--quality {area}={state} needs a note: {'why it was not checked' if state == 'none' else 'what was run or read'}")
        out[area] = {"state": state, "note": note}
    return out


def verify_cli(args: list[str], *, gl: Any) -> None:
    """`greenlight.py verify` CLI entrypoint."""
    ap = _build_verify_parser()
    a = ap.parse_args(args)
    if a.verdict != "reset" and not re.fullmatch(r"[0-9a-f]{7,40}", a.sha):
        ap.error("--sha needs the commit it checked (7-40 hex digits): a verdict is pinned to it")
    try:
        quality = parse_quality(a.quality)
    except ValueError as e:
        ap.error(str(e))
    gf = gl._load_grade_files(a.grade_file)
    scores = a.score if a.score else gf.get("scores")
    if a.tier and gf.get("tier") and a.tier != str(gf["tier"]):
        ap.error(f"--tier {a.tier} conflicts with the grade file's tier {gf['tier']}: rerun the try-out at the tier you mean")
    stale = [s for s in gf.get("shas") or () if not (re.fullmatch(r"[0-9a-f]{7,40}", s) and (a.sha.startswith(s) or s.startswith(a.sha)))]
    if a.verdict not in ("fail", "reset") and stale:
        ap.error(f"a --grade-file was made at {stale[0][:12]}, not {a.sha[:12]}: run the try-out again on this commit, or record "
                 "it without that --grade-file")
    tier, required = gl._verify_tier_and_gates(a, gf)
    if a.verdict == "pass" and not (scores and gf.get("gates")):
        ap.error("a pass is graded: record auto with every --score and a --grade-file whose required gates ran "
                 "(tryout.py run or web_env.py verify writes one); without them it would only file as uncertain")
    try:
        rec = gl.verify_record(
            a.project, a.iid, a.verdict, sha=a.sha,
            summary=a.summary or str(gf.get("summary") or ""),
            evidence=a.evidence,
            defects=[*(gf.get("defects") or ()), *a.defect],
            unproven=[*(gf.get("unproven") or ()), *a.unproven],
            screenshots=[*(gf.get("screenshots") or ()), *a.screenshot],
            scores=scores, gates=gf.get("gates"),
            tier=tier,
            runner=a.runner or str(gf.get("runner") or ""),
            scenarios=gf.get("scenarios") or (),
            telemetry=gf.get("telemetry"),
            comparisons=gf.get("comparisons") or (),
            provider=str(gf.get("provider") or ""),
            workspace=a.workspace,
            required_gates=required,
            required_scenarios=gf.get("required_scenarios") or (),
            revision_verified=gf.get("revision_verified", True) is True,
            quality=quality,
        )
    except ValueError as e:  # a verify.json it can't read: nothing was written
        sys.exit(f"greenlight.py verify: {e}")
    if rec and (silent := [k for k in QUALITY if k not in quality]):
        print(f"greenlight.py verify: no --quality for {', '.join(silent)}: Runway shows them as not checked", file=sys.stderr)
    print(json.dumps(rec or {"reset": f"{a.project}#{a.iid}"}, indent=1))
