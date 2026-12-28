#!/usr/bin/env python3
"""error_reports: a new crash in the diagnostic trail, offered as a public GitHub issue (`diag.py bug`, issue 777).

    echo '{"op": "status"}' | diag.py bug                        the newest error nobody has filed or skipped, with its whole report
    echo '{"op": "file", "id": ID, "upto": TS}' | diag.py bug    file it with gh, or return GitHub's form filled in
    echo '{"op": "skip", "id": ID, "upto": TS}' | diag.py bug    don't ask about it again in this version

Only a script's uncaught exception and a page's JavaScript error count, and only with a place in the code: a failure Greenlight
handled, or one the network, a sign-in or a timeout caused, isn't a bug to report. A report is built from diag.clean()'s fields
(versions, component, type, class, code location, count), never from free text, and passes diag.gate() before it is sent.
`status` never files: the app decides, from the setting that lives on the Mac. "auto" marks a report nobody clicked, and only an
error first seen after "auto_since", when automatic filing was turned on, may go that way: the ones already waiting stay yours.
State: $GREENLIGHT_HOME/diag/bug-reports.json.
"""
import contextlib
import hashlib
import json
import platform
import subprocess
import sys
import time
import urllib.parse

import bug_notices
import diag
from _gl import state_io

KINDS = ("uncaught", "js_error")
ENVIRONMENT = {"auth", "sso", "rate_limit", "timeout", "network", "ssh_mux", "transient", "disk_full"}  # the machine's or the forge's trouble, not our code's
DEV_TOOLS = ("run_", "test", "probe", "fuzz_", "tryout")  # components the test suites run as
PAGES = {"dashboard": ("dashboard.html", "The dashboard"), "terminal": ("terminal.html", "The Basement")}
NAMES = {"greenlight": "The workspace scan", "chat": "Greenlight's chat", "dash": "The dashboard's data"}
DAY = 86400
AUTO_CAP = 3  # issues a day filed without a click; past it, the app asks
LABEL = "auto-report"


def state_path():
    return diag.home() / "diag" / "bug-reports.json"


def load(now):
    """The state, with a baseline on the first run: errors from before it are never asked about."""
    s = state_io.read_json(state_path(), None)
    s = s if isinstance(s, dict) else {}
    out = {"since": s.get("since") or now, "versions": s.get("versions") or [], "done": s.get("done") or {}, "auto": s.get("auto") or []}
    if diag.version() not in out["versions"]:  # an error from another checkout (a branch being worked on) isn't this install's
        out["versions"] = [*out["versions"], diag.version()][-50:]
    if out != s:
        save(out)
    return out


def save(s):
    s["done"] = dict(sorted(s["done"].items(), key=lambda kv: kv[1]["at"])[-200:])
    s["auto"] = s["auto"][-20:]
    state_io.write_json_atomic(state_path(), s, mode=0o600)


def place(e):
    """(the code location without its line, with it) for an error worth a report, else None."""
    if e.get("kind") == "js_error":
        line = e.get("line")
        if e.get("page") not in PAGES or not e.get("name") or not isinstance(line, int) or line <= 0 or e.get("v") in (None, "unknown"):
            return None  # an unhandled rejection has no line; an unversioned app is a dev build
        file = PAGES[e["page"]][0]
        return file, f"{file}:{line}"
    if (e.get("kind") != "uncaught" or not e.get("err") or e["err"] == "ConfigError" or e.get("msg_class") in ENVIRONMENT
            or str(e.get("comp", "")).startswith(DEV_TOOLS)):
        return None
    parts = (e.get("where") or [""])[-1].rsplit(":", 2)
    return (f"{parts[0]}:{parts[2]}", ":".join(parts)) if len(parts) == 3 else None


def signature(e, where):
    """Stable across versions (no line number) and installs (no salt). All letters: a digit run can look like a phone number."""
    key = json.dumps([e.get("comp"), e["kind"], e.get("err") or e.get("name"), e.get("msg_class"), where])
    return "gle-" + hashlib.sha256(key.encode()).hexdigest()[:12].translate(str.maketrans("0123456789", "ghijklmnop"))


def _collect_groups(s, app_events, now, upto=None, after_by_sig=None, skip_done=True):
    """Group matching crash/js_error events since the baseline by signature."""
    after, seen = max(s["since"], now - 7 * DAY), set()
    groups: dict[str, dict] = {}
    sent = [e for e in app_events if isinstance(e, dict) and isinstance(e.get("ts"), int | float)]
    for e in sorted(map(diag.clean, [*diag.read(after, kinds=KINDS), *sent]), key=lambda e: e.get("ts", 0)):
        ts, key, at = e.get("ts", 0), json.dumps(e, sort_keys=True), place(e)
        if not at or key in seen or ts <= after or (upto and ts > upto) or (e["kind"] == "uncaught" and e.get("v") not in s["versions"]):
            continue
        seen.add(key)  # the app's events arrive twice when it shares this machine
        sig = signature(e, at[0])
        if skip_done and ts <= s["done"].get(sig, {}).get("at", 0):
            continue
        if after_by_sig is not None:
            if sig not in after_by_sig or ts <= after_by_sig[sig]:
                continue
        g = groups.setdefault(sig, {"id": sig, "count": 0, "first": ts})
        g.update(e=e, at=at, last=ts, count=g["count"] + 1)
    return groups


def found(s, app_events, now, upto=None):
    """Errors since the baseline that nobody has filed or skipped, newest first."""
    groups = _collect_groups(s, app_events, now, upto=upto, skip_done=True)
    # settled: filed or skipped in this version, or less than a day ago (a version can change many times a day)
    old = s["done"]
    return sorted((g for k, g in groups.items() if k not in old or (g["e"].get("v") != old[k]["v"] and g["last"] - old[k]["at"] >= DAY)),
                  key=lambda g: -g["last"])


def _reopen_groups(s, store, app_events, now, upto=None):
    """Recent error occurrences after the fix for tracked fixed signatures."""
    floors: dict[str, float] = {}
    for rec in store["records"]:
        sig = rec.get("sig")
        if sig and rec.get("status") == "fixed" and rec.get("fix_commit"):
            floors[sig] = max(float(rec.get("hit_at") or 0), float(rec.get("fixed_at") or 0), float(rec.get("reopened_at") or 0))
    if not floors:
        return {}
    return _collect_groups(s, app_events, now, upto=upto, after_by_sig=floors, skip_done=False)


def render(g):
    """What the popover shows and exactly what is filed: the same events (`upto`) always give the same text."""
    e = g["e"]
    page = e["kind"] == "js_error"
    err = {"comp": e.get("comp"), "kind": e["kind"], "err": e.get("err") or e.get("name"), "msg_class": e.get("msg_class"),
           "where": [g["at"][1]] if page else e["where"], "count": g["count"]}
    d = {"version": e.get("v"), "error": {k: v for k, v in err.items() if v is not None}}
    if not page:  # a page's error happened on the Mac, which may not be this machine
        env = {"os": platform.system(), "os_release": platform.release(), "python": platform.python_version()}
        d["env"] = {k: v for k, v in env.items() if diag.token(v)}
    body = ("Greenlight hit this error. The report holds its type, its place in the code and version numbers: no messages, names or logs.\n\n"
            f"```json\n{json.dumps(d, indent=1)}\n```\n\nError signature: `{g['id']}`\n")
    name = PAGES[e["page"]][1] if page else NAMES.get(str(e.get("comp")), f"Greenlight's {e.get('comp')} script")
    return {"id": g["id"], "upto": g["last"], "name": name, "err": err["err"], "where": g["at"][1], "count": g["count"],
            "title": f"{err['err']} in {g['at'][0]}", "body": body}


def shareable(r, hit):
    return not (hit(r["title"]) or hit(r["body"]))


def waiting(g, j, now):
    """Whether the error was here before automatic filing was turned on (no time given: assume so, so nothing files itself)."""
    since = j.get("auto_since")
    return g["first"] <= (since if isinstance(since, int | float) and since > 0 else now)


def _check_notices(s, j, app_events, now):
    """Sync tracked bug records and return (fixed_notices, reopen_candidate, suppressed_sigs)."""
    cur_v = j.get("current_version") if isinstance(j.get("current_version"), str) else None
    try:
        with state_io.file_lock(bug_notices.lock_path()):
            store = bug_notices.load_store(now)
            fixed_notices, ch1 = bug_notices.installed_fixes(store, current_version=cur_v, now=now)
            reopen_g = _reopen_groups(s, store, app_events, now)
            reopen, suppressed, ch2 = bug_notices.find_reopen_candidate(store, reopen_g, current_version=cur_v)
            if ch1 or ch2:
                bug_notices.save_store(store)
            return fixed_notices, reopen, suppressed
    except OSError:
        return [], None, set()


def status(s, j, app_events, now):
    fixed_notices, reopen, suppressed = _check_notices(s, j, app_events, now)
    gs = [g for g in found(s, app_events, now) if g["id"] not in suppressed]
    if "auto_since" in j:  # automatic: one that can file itself isn't held up behind one that waits for a click
        gs.sort(key=lambda g: waiting(g, j, now))
    rs = [render(g) | ({"waiting": True} if "auto_since" in j and waiting(g, j, now) else {}) for g in gs]
    try:
        hit = diag.gate()
        rs = [r for r in rs if shareable(r, hit)]  # one that could never be sent isn't worth asking about
    except Exception:  # noqa: BLE001 - the check can't run: still show the error; `file` refuses and says why
        pass
    auto = [a for a in s["auto"] if now - a["at"] < DAY]
    out: dict = {"ok": True, "pending": rs[0] if rs else None, "auto": auto[-1] if auto else None, "capped": len(auto) >= AUTO_CAP}
    if fixed_notices:
        out["fixed_notices"] = fixed_notices
    if reopen:
        out["reopen"] = reopen
    return out


def existing(gh, sig):
    """The open issue that already carries this signature, or None. Raises when GitHub can't say: then nothing is filed."""
    p = diag.gh_run(gh, "issue", "list", "--repo", diag.REPO, "--state", "open", "--search", f'"{sig}" in:body', "--json", "url,body")
    if p.returncode:
        raise OSError(p.stderr.strip()[-300:] or "gh issue list failed")
    return next((i["url"] for i in json.loads(p.stdout or "[]") if sig in (i.get("body") or "")), None)


def create(gh, r):
    args = ["issue", "create", "--repo", diag.REPO, "--title", r["title"], "--body-file", "-"]
    p = diag.gh_run(gh, *args, "--label", LABEL, text=r["body"])
    if p.returncode and "label" in p.stderr.lower():  # no such label, or an account that can't set one: gh checks before it creates
        p = diag.gh_run(gh, *args, text=r["body"])
    if p.returncode or not p.stdout.strip():
        raise OSError(p.stderr.strip()[-300:] or "gh issue create failed")
    return p.stdout.strip().splitlines()[-1]


def file(s, j, app_events, now):
    sig, auto = j.get("id"), j.get("auto") is True
    if auto and len([a for a in s["auto"] if now - a["at"] < DAY]) >= AUTO_CAP:
        return {"ok": True, "filed": False, "capped": True}
    g = next((g for g in found(s, app_events, now, j.get("upto")) if g["id"] == sig), None)
    if not g:
        done = s["done"].get(sig) or {}  # another window got here first
        return ({"ok": True, "filed": False, "known": True, "url": done["url"]} if done.get("url")
                else {"ok": False, "reason": "This error is no longer in the diagnostic trail."})
    if auto and waiting(g, j, now):
        return {"ok": True, "filed": False, "waiting": True}
    r = render(g)
    try:
        ok = shareable(r, diag.gate())
    except Exception:  # noqa: BLE001 - whatever stops the check from running, nothing leaves
        return {"ok": False, "blocked": True, "reason": "The privacy check couldn't load."}
    if not ok:
        return {"ok": False, "blocked": True, "reason": "The privacy check found something private in the report."}
    gh = diag.find_gh()
    if not gh or diag.gh_run(gh, "auth", "status", "--hostname", "github.com").returncode:
        q = urllib.parse.urlencode({"title": r["title"], "body": r["body"]})
        return {"ok": True, "filed": False, "form": f"https://github.com/{diag.REPO}/issues/new?{q}"}
    known = existing(gh, sig)
    url = known or create(gh, r)
    s["done"][sig] = {"v": g["e"].get("v"), "at": now, "url": url}
    if auto and not known:
        s["auto"].append({"at": now, "url": url, "name": r["name"]})
    save(s)
    with contextlib.suppress(OSError), state_io.file_lock(bug_notices.lock_path()):
        store = bug_notices.load_store(now)
        bug_notices.record_bug(
            store, title=r["title"], url=url, repo=diag.REPO, sig=sig,
            source="detected_known" if known else "detected_filed",
            hit_v=g["e"].get("v"), now=now,
            err=r["err"], where=r["where"], comp=g["e"].get("comp"), kind=g["e"].get("kind"),
            checked_at=now,
        )
        bug_notices.save_store(store)
    return {"ok": True, "filed": not known, "known": bool(known), "url": url}


def _run_notice_op(op, s, j, app, now):
    """Handle bug-fix notice and reopen operations (issue #1159)."""
    if op == "notices":
        fixed_notices, reopen, _ = _check_notices(s, j, app, now)
        return {"ok": True, "fixed_notices": fixed_notices, "reopen": reopen}
    with state_io.file_lock(bug_notices.lock_path()):
        store = bug_notices.load_store(now)
        if op == "fixes_for_update":
            tb = j.get("target_build")
            fixes, changed = bug_notices.fixes_for_update(
                store,
                target_version=j.get("target_version") if isinstance(j.get("target_version"), str) else None,
                target_commit=j.get("target_commit") if isinstance(j.get("target_commit"), str) else None,
                target_build=tb if isinstance(tb, int) and not isinstance(tb, bool) else None,
                current_version=j.get("current_version") if isinstance(j.get("current_version"), str) else None,
                now=now,
            )
            if changed:
                bug_notices.save_store(store)
            return {"ok": True, "fixes": fixes}
        if op == "ack_fixes":
            ids = j.get("ids") if isinstance(j.get("ids"), list) else []
            ver = j.get("version") if isinstance(j.get("version"), str) else None
            via = j.get("via") if isinstance(j.get("via"), str) else "installed"
            acked = bug_notices.ack_fixes(store, ids, version=ver, via=via, now=now)
            if acked:
                bug_notices.save_store(store)
            return {"ok": True, "acked": acked}
        if op == "record_form":
            title = str(j.get("title") or "").strip()
            if not title:
                return {"ok": False, "reason": "Missing report title."}
            repo = j.get("repo") if isinstance(j.get("repo"), str) and j.get("repo") else diag.REPO
            ver = j.get("version") if isinstance(j.get("version"), str) else diag.version()
            bug_notices.record_form(store, title=title, repo=repo, hit_v=ver, now=now)
            bug_notices.save_store(store)
            return {"ok": True}
        if op == "reopen":
            sig = str(j.get("id") or "")
            upto = j.get("upto") if isinstance(j.get("upto"), int | float) else None
            shown = j.get("shown") if isinstance(j.get("shown"), str) else None
            groups = _reopen_groups(s, store, app, now, upto=upto)
            try:
                res = bug_notices.reopen_issue(store, sig, groups.get(sig), shown=shown, now=now)
            except (ValueError, subprocess.SubprocessError):
                return {"ok": False, "reason": "GitHub didn't answer. Try again."}
            if res.get("ok") and (res.get("reopened") or res.get("commented")):
                bug_notices.save_store(store)
            return res
        if op == "reopen_skip":
            sig = str(j.get("id") or "")
            ver = j.get("version") if isinstance(j.get("version"), str) else None
            res = bug_notices.reopen_skip(store, sig, version=ver)
            bug_notices.save_store(store)
            return res
        if op == "tracked":
            return {"ok": True, "records": store["records"]}
    return {"ok": False}


NOTICE_OPS = frozenset({"notices", "fixes_for_update", "ack_fixes", "record_form", "reopen", "reopen_skip", "tracked"})


def run(j):
    app = j.get("app_events") if isinstance(j.get("app_events"), list) else []
    now, op = time.time(), j.get("op")
    try:
        with state_io.file_lock(state_path().with_suffix(".lock")):  # two windows, or two Macs, never file one error twice
            s = load(now)
            if op == "status":
                return status(s, j, app, now)
            if op == "file":
                try:
                    return file(s, j, app, now)
                except (ValueError, subprocess.SubprocessError):
                    return {"ok": False, "reason": "GitHub didn't answer. Try again."}
            if op in NOTICE_OPS:
                return _run_notice_op(op, s, j, app, now)
            g = next((g for g in found(s, app, now, j.get("upto")) if g["id"] == j.get("id")), None) if op == "skip" else None
            if g:
                s["done"][g["id"]] = {"v": g["e"].get("v"), "at": now}
                save(s)
                if j.get("form") is True:
                    r = render(g)
                    with contextlib.suppress(OSError), state_io.file_lock(bug_notices.lock_path()):
                        store = bug_notices.load_store(now)
                        bug_notices.record_form(
                            store, title=r["title"], repo=diag.REPO, sig=g["id"],
                            hit_v=g["e"].get("v"), now=now,
                            err=r["err"], where=r["where"], comp=g["e"].get("comp"), kind=g["e"].get("kind"),
                        )
                        bug_notices.save_store(store)
            return {"ok": op == "skip"}
    except OSError as e:
        return {"ok": False, "reason": str(e)[-300:]}


def main():
    try:
        j = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        j = {}
    print(json.dumps(run(j if isinstance(j, dict) else {})))
