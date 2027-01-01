"""Read-only Actions scorecard. Run from the checkout with gh authenticated."""
from __future__ import annotations

import argparse
import collections
import concurrent.futures
import datetime as dt
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ci_matrix  # noqa: E402
import diag  # noqa: E402

Row = dict[str, Any]
REPO = "repos/{owner}/{repo}/"
SWIFT = "macos-swift (swift)"
DESKTOP = {SWIFT, *(f"macos-swift (native-ui-{n})" for n in ci_matrix.NATIVE)}
IOS = {f"iphone ({n})" for n in (*ci_matrix.PHONE, "remaining")}


def api(path: str) -> Any:
    with diag.span("ci_api"):
        return json.loads(subprocess.check_output(["gh", "api", REPO + path], timeout=45))


def stamp(s: str) -> float:
    parsed = dt.datetime.fromisoformat(s)
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)).timestamp()


def runs(since: float, end: float) -> list[Row]:
    def iso(t: float) -> str:
        return dt.datetime.fromtimestamp(t, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    result: dict[int, Row] = {}
    for page in range(1, 11):
        data = api(f"actions/workflows/tests.yml/runs?created={iso(since)}..{iso(end)}&per_page=100&page={page}")
        if data["total_count"] > 1000:
            raise ValueError("More than 1000 runs. Shorten the measurement window.")
        batch = data["workflow_runs"]
        result.update((r["id"], r) for r in batch)
        if len(batch) < 100:
            break
    return list(result.values())


def mac(job: Row) -> bool:
    return job["name"].startswith(("macos-swift (", "iphone (")) and job["conclusion"] != "skipped"


def optional_api(path: str) -> Any:
    # A force-pushed commit can disappear while its workflow jobs remain available.
    try:
        return api(path)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        print("Optional PR metadata unavailable. Replay may be incomplete.", file=sys.stderr)
        return None


def valid_shadow(value: str) -> bool:
    desktop, _, ios = value.partition("/")
    return set(desktop.split(",")) <= ci_matrix.NATIVE | {"swift"} and set(ios.split(",")) <= {*ci_matrix.PHONE, "remaining"}


def load(run: Row) -> Row:
    jobs: dict[int, Row] = {}
    for attempt in range(1, run["run_attempt"] + 1):
        data = api(f"actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100")
        if data["total_count"] > 100:
            raise ValueError("Incomplete jobs list")
        for j in data["jobs"]:
            # GitHub copies successful jobs into a failed-job rerun with new IDs and the original start time.
            if attempt > 1 and j["started_at"] and j["created_at"] and stamp(j["started_at"]) < stamp(j["created_at"]):
                continue
            jobs[j["id"]] = j
    run["jobs"] = list(jobs.values())
    pr = next(iter(run["pull_requests"]), None)
    run["number"] = pr["number"] if pr else None
    if run["event"] == "pull_request" and any(map(mac, run["jobs"])):
        run["shadow"] = next((s["name"][7:] for j in jobs.values() if j["name"] == "changes"
                              for s in j["steps"] if s["name"].startswith("Shadow ") and s["conclusion"] == "success"
                              and valid_shadow(s["name"][7:])), "")
        if not pr:
            candidates = optional_api(f"commits/{run['head_sha']}/pulls?per_page=100") or []
            matches = [p for p in candidates if p["head"]["ref"] == run["head_branch"]]
            if len(matches) == 1:
                pr = matches[0]
                run["number"] = pr["number"]
        if pr and not run["shadow"] and pr["head"]["sha"] == run["head_sha"]:
            diff = optional_api(f"compare/{pr['base']['sha']}...{run['head_sha']}") or {}
            files = diff.get("files", [])
            if 0 < len(files) < 300:
                run["paths"] = [f[k] for f in files for k in ("filename", "previous_filename") if k in f]
    return run


def quantiles(seconds: list[float]) -> Row:
    ordered = sorted(seconds)
    return {"n": len(seconds), **{f"p{p}": round(ordered[math.ceil(len(ordered)*p/100)-1] / 60, 2)
                                  for p in (50, 95) if ordered}}


def replay(run: Row, costs: dict[int, float], start: float, end: float) -> Row:
    if run.get("shadow"):
        desktop, ios = run["shadow"].split("/")
        native, phone = set(desktop.split(",")), set(ios.split(","))
    else:
        native, phone = ci_matrix.affected(run.get("paths", []))
        if ci_matrix.needs_swift(run.get("paths", [])):
            native.add("swift")
    keep = {SWIFT if n == "swift" else f"macos-swift (native-ui-{n})" for n in native}
    keep.update(f"iphone ({n})" for n in phone)
    # Retired shard names still cost time, but we cannot infer which of their tests would run today.
    omitted_names = (DESKTOP | IOS) - keep
    omitted = [j for j in run["jobs"] if mac(j) and j["name"] in omitted_names]
    return {"omitted": [j["name"] for j in omitted if j["run_attempt"] == 1], "saved": sum(costs.get(j["id"], 0) for j in omitted),
            "misses": sorted({j["name"] for j in omitted if j["conclusion"] in ("failure", "timed_out")
                              and j["completed_at"] and start <= stamp(j["completed_at"]) < end})}


def mac_pool(job: Row) -> str:
    labels = {label.lower() for label in job.get("labels") or []}
    if "self-hosted" in labels:
        return "self_hosted"
    return "hosted" if "xcode-27" in labels else "unknown"


def profile(jobs: list[Row], start: float, end: float) -> Row:
    waits: dict[str, list[float]] = collections.defaultdict(list)
    durations: dict[str, list[float]] = collections.defaultdict(list)
    errors: collections.Counter[str] = collections.Counter()
    spent: dict[str, float] = collections.defaultdict(float)
    pools: dict[str, float] = collections.defaultdict(float)
    retries: dict[str, float] = collections.defaultdict(float)
    costs = {}
    for j in jobs:
        if not j["runner_name"] or not j["started_at"]:
            continue
        a = stamp(j["started_at"])
        b = stamp(j["completed_at"]) if j["completed_at"] else end
        seconds = max(0., min(end, b) - max(start, a))
        if not seconds:
            continue
        name = j["name"]
        if start <= a and j["created_at"] and stamp(j["created_at"]) <= a:
            waits[name].append(a - stamp(j["created_at"]))
        if b <= end and j["conclusion"] == "success":
            durations[name].append(b-a)
        if j["conclusion"] in ("failure", "timed_out") and b <= end:
            step = next((s["name"] for s in j["steps"] if s["conclusion"] == "failure"), j["conclusion"])
            errors[f"{name} / {step}"] += 1
        if mac(j):
            pools[mac_pool(j)] += seconds
            costs[j["id"]] = seconds
            spent["total"] += seconds
            if j["conclusion"] == "cancelled":
                spent["cancelled"] += seconds
            if j["run_attempt"] > 1:
                spent["retry"] += seconds
                retries[name] += seconds
    return {"minutes": {k: round(v/60, 2) for k, v in spent.items()}, "failures": errors,
            "runner_minutes": {k: round(v/60, 2) for k, v in pools.items()},
            "retry_minutes_by_job": {k: round(v/60, 2) for k, v in retries.items()},
            "jobs": {k: {"wait_min": quantiles(waits[k]), "run_min": quantiles(durations[k])}
                     for k in sorted(waits.keys() | durations.keys())}, "costs": costs}


def count_shadow(r: Row, start: float, end: float, shadow: collections.Counter[str]) -> None:
    if not r.get("shadow"):
        return
    desktop, ios = r["shadow"].split("/")
    done = {j["name"]: stamp(j["completed_at"]) for j in r["jobs"]
            if j["run_attempt"] == 1 and j["conclusion"] == "success" and j["completed_at"]}
    for platform, proposal, required in (("desktop", desktop, DESKTOP), ("ios", ios, IOS)):
        if len(proposal.split(",")) < len(required) and required <= done.keys():
            if start <= max(done[name] for name in required) < end:
                shadow[platform] += 1


def score(history: list[Row], start: float, end: float) -> Row:
    report = profile([j for r in history for j in r["jobs"]], start, end)
    costs = report.pop("costs")
    passed: dict[int, set[str]] = collections.defaultdict(set)
    first: collections.Counter[str] = collections.Counter()
    misses = {}
    missing = set()
    saved = 0.
    replayed = 0
    projected = 0.
    shadow: collections.Counter[str] = collections.Counter()
    hourly: dict[str, set[int]] = collections.defaultdict(set)
    superseded = 0
    latest = {r["number"]: r["id"] for r in sorted(history, key=lambda r: r["id"]) if r.get("number")}
    for r in history:
        if r["event"] != "pull_request" or not any(map(mac, r["jobs"])):
            continue
        count_shadow(r, start, end, shadow)
        prediction = replay(r, costs, start, end)
        saved += prediction["saved"]
        created = start <= stamp(r["created_at"]) < end
        if created and r.get("number") and r.get("conclusion") == "cancelled" and latest[r["number"]] > r["id"]:
            superseded += 1
        if created and (r.get("paths") or r.get("shadow")):
            projected += sum(report["jobs"].get(n, {}).get("run_min", {}).get("p50", 0) for n in prediction["omitted"])
            replayed += 1
        if prediction["misses"]:
            misses[r["id"]] = prediction["misses"]
        for j in r["jobs"]:
            if j["name"] != "ci-gate" or not j["completed_at"] or not start <= stamp(j["completed_at"]) < end:
                continue
            if j["run_attempt"] == 1:
                first[j["conclusion"]] += 1
            if j["conclusion"] == "success":
                if not r["number"]:
                    missing.add(r["id"])
                    continue
                hourly[j["completed_at"][:13]].add(r["number"])
                passed[r["number"]].update("ios" if x["name"].startswith("iphone") else "desktop"
                                           for x in r["jobs"] if mac(x))
    hours = (end-start)/3600
    total = report["minutes"].get("total", 0)
    pools = report["runner_minutes"]
    attempts = first["success"] + first["failure"]
    return {**report, "distinct_green": len(passed), "green_per_hour": round(len(passed)/hours, 3),
            "hourly_utc": {k: len(v) for k, v in hourly.items()}, "superseded_candidates": superseded,
            "first_pass_rate": round(first["success"]/attempts, 3) if attempts else None,
            "category": collections.Counter("+".join(sorted(k)) for k in passed.values()),
            "unresolved_green_runs": sorted(missing), "first_gate": first,
            "mac_minutes_per_green": round(total/len(passed), 2) if passed else None,
            "five_slot_utilization": None if "unknown" in pools else round(pools.get("hosted", 0)/(hours*300), 3),
            "replay": {"runs_with_diff": replayed, "complete_shadow": shadow,
                       "omitted_first_attempt_demand_min": round(projected, 2), "avoidable_mac_minutes": round(saved/60, 2), "missed_failures": misses}}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hours", type=int, default=6, choices=range(1, 25))
    parser.add_argument("--end", help="ISO 8601 UTC end time")
    args = parser.parse_args()
    end = stamp(args.end) if args.end else dt.datetime.now(dt.UTC).timestamp()
    start = end - args.hours*3600
    # Include gates which were already in flight at the start of the window.
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        history = list(pool.map(load, runs(start-12*3600, end)))
    report = score(history, start, end)
    merged = api("pulls?state=closed&sort=updated&direction=desc&per_page=100")
    latency = [(stamp(p["merged_at"])-stamp(p["created_at"])) for p in merged
               if p["merged_at"] and start <= stamp(p["merged_at"]) < end]
    report["merge_latency_min"] = quantiles(latency)
    report["merges_truncated"] = len(merged) == 100 and stamp(merged[-1]["updated_at"]) >= start
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    diag.install("ci_bench")
    main()
