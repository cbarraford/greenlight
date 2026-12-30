"""python3 tests/test_incremental_scan.py: single-flight scans, `scan --workspace`, the updated_at MR cache, 429 backoff,
per-project forge outages (`_stale_forge`), strict CLI args, and forge calls routed through greenlight.run(). No network."""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
_tmp = tempfile.mkdtemp()
os.environ.update(GREENLIGHT_HOME=_tmp, GLAB_CONFIG_DIR=os.path.join(_tmp, "no-glab-cfg"), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight or glab
for _v in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN"):
    os.environ.pop(_v, None)

import contextlib  # noqa: E402
import fcntl  # noqa: E402
import io  # noqa: E402
import json  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import types  # noqa: E402
from unittest import mock  # noqa: E402

import greenlight  # noqa: E402
import audit  # noqa: E402
import cleanup  # noqa: E402
import orchestrate  # noqa: E402

STATE = greenlight.STATE
greenlight.diag.version()  # diag reads the git SHA once: do it before subprocess.run is mocked
audit.merge_verdict = lambda ws, mr: {"ok": True, "failed": [], "target_oid": "base1"}


def reset_state():
    for name in ("last.json", "mr_cache.json", "scan.done", "scan_id", "scan_error.json", "pinged.json", "outbox.jsonl"):
        (STATE / name).unlink(missing_ok=True)
    greenlight._backoff["spent"] = 0.0


def proc(rc=0, out="", err=""):
    return types.SimpleNamespace(returncode=rc, stdout=out, stderr=err)


# ---- 429 / rate-limit retry with backoff + jitter
reset_state()
waits = []
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 429 Too Many Requests"),
                                                                    proc(1, err="glab: 429 rate limit exceeded"),
                                                                    proc(0, out="[]")]) as ran, \
        mock.patch.object(greenlight.time, "sleep", side_effect=waits.append):
    assert greenlight.run(["glab", "api", "projects"], tries=1) == "[]"  # a 429 retries even when the caller asked for 1 try
assert ran.call_count == 3 and len(waits) == 2
assert all(0 < w <= greenlight.RATE_LIMIT_MAX_WAIT for w in waits), waits
assert waits[0] >= 5 and waits[1] >= 10, "rate-limit waits back off exponentially from 5 s"
assert ran.call_args.kwargs["encoding"] == "utf-8" and ran.call_args.kwargs["errors"] == "replace"

waits.clear()
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="429 Too Many Requests\nRetry-After: 7"), proc(0, out="ok")]), \
        mock.patch.object(greenlight.time, "sleep", side_effect=waits.append):
    assert greenlight.run(["gh", "api", "user"]) == "ok"
assert 7 <= waits[0] <= greenlight.RATE_LIMIT_MAX_WAIT, "Retry-After is honoured (bounded)"
with mock.patch.object(greenlight.random, "uniform", return_value=0):
    assert greenlight.retry_wait(0, "Retry-After: 999", True) == greenlight.RATE_LIMIT_MAX_WAIT  # capped
    assert greenlight.retry_wait(3, "429", True) == greenlight.RATE_LIMIT_MAX_WAIT
    assert greenlight.retry_wait(1) == 4  # plain transient backoff unchanged: 2 s, 4 s, ...
assert len({greenlight.retry_wait(0, "429", True) for _ in range(20)}) > 1, "jittered"

# the rate limit keeps retrying up to RATE_LIMIT_TRIES, then fails with msg_class rate_limit
greenlight._backoff["spent"] = 0.0  # the checks above spent some of this process's budget
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429 Too Many Requests")) as ran, \
        mock.patch.object(greenlight.time, "sleep"):
    try:
        greenlight.run(["glab", "api", "x"])
        raise AssertionError("must fail")
    except RuntimeError as e:
        assert e._gl_class == "rate_limit" and e._gl_rc == 1 and e._gl_err.startswith("429")
assert ran.call_count == greenlight.RATE_LIMIT_TRIES

# the process-wide budget: once spent, a 429 fails at once instead of sleeping out a tick
greenlight._backoff["spent"] = greenlight.RATE_LIMIT_BUDGET
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429")) as ran, \
        mock.patch.object(greenlight.time, "sleep") as slept, contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "x"], tries=3)
assert ran.call_count == 1 and not slept.called
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="HTTP 429")) as ran, \
        mock.patch.object(greenlight.time, "sleep") as slept, contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "x"], tries=3)
assert ran.call_count == 1 and not slept.called  # a real 429 with the budget spent: fails at once
greenlight._backoff["spent"] = 0.0

# GitHub's used-up hourly allowance resets up to an hour later: fails at once, still as rate_limit. The secondary one is retried
for err, sends in (("GraphQL: API rate limit already exceeded for user ID 1.", 1), ("HTTP 403: API rate limit exceeded for user ID 1.", 1),
                   ("You have exceeded a secondary rate limit. Please wait a few minutes", greenlight.RATE_LIMIT_TRIES)):
    greenlight._backoff["spent"] = 0.0
    with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err=err)) as ran, \
            mock.patch.object(greenlight.forge_limit, "_refused_reset", return_value=None), \
            mock.patch.object(greenlight.time, "sleep") as slept:
        try:
            greenlight.run(["gh", "pr", "list"], tries=3)
            raise AssertionError("must fail")
        except RuntimeError as e:
            info = greenlight.scan_failure(e)
    assert ran.call_count == sends and slept.called == (sends > 1), (err, ran.call_count)
    assert info["class"] == "rate_limit" and "an hour" in info["fix"], info
greenlight._backoff["spent"] = 0.0

# a full disk under any tool says so, and what to do
info = greenlight.scan_failure(RuntimeError("orca worktree list: No space left on device"))
assert (info["class"], info["msg"], info["fix"]) == ("disk_full", "Orca disk full", "free up disk space, then ↻"), info
# so does a broken shared ssh connection, which was "network" or "other" before it had a class of its own (#986)
info = greenlight.scan_failure(RuntimeError("orca worktree list: mux_client_request_session: write packet: Broken pipe"))
assert (info["class"], info["msg"], info["fix"]) == ("ssh_mux", "Orca shared SSH connection failed", "try ↻ again"), info

# who am I: gitlab.com answers 429 to a glab nobody signed in, so it isn't waited out; gh's name stands in for ME_RETRY, then
# glab is asked again and its name is kept for good
_glab_429, _now = proc(1, err="glab: HTTP 429"), greenlight.time.time()
with mock.patch.object(greenlight.subprocess, "run", side_effect=[
        _glab_429, proc(0, out='{"login": "octo"}'), _glab_429, proc(1, err="offline"),
        proc(0, out='{"username": "octo-gl"}')]) as ran, \
        mock.patch.object(greenlight.time, "sleep") as slept, mock.patch.object(greenlight.time, "time", return_value=_now) as clock:
    assert greenlight.whoami() == "octo" and ran.call_count == 2 and not slept.called
    clock.return_value = _now + greenlight.ME_RETRY - 1
    assert greenlight.whoami() == "octo" and ran.call_count == 2, "asked once, not in every process"
    clock.return_value = _now + greenlight.ME_RETRY + 1
    assert greenlight.whoami() == "octo" and ran.call_count == 4, "neither answers: the name we had, not none"
    assert greenlight.whoami() == "octo-gl" and ran.call_count == 5
    clock.return_value = _now + 10 * greenlight.ME_RETRY
    assert greenlight.whoami() == "octo-gl" and ran.call_count == 5
(STATE / "me.json").unlink()
# a me.json of the wrong shape is asked again, never a crash
for _kept in ('["octo"]', '{"me": "octo", "until": null}'):
    (STATE / "me.json").write_text(_kept)
    with mock.patch.object(greenlight.subprocess, "run", return_value=proc(0, out='{"username": "octo-gl"}')) as ran:
        assert greenlight.whoami() == "octo-gl" and ran.call_count == 1, _kept
(STATE / "me.json").unlink()

# not a forge, not retried on a 429 unless the caller asked for tries; a 5xx with tries=1 isn't retried either
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="429")) as ran, mock.patch.object(greenlight.time, "sleep"), \
        contextlib.suppress(RuntimeError):
    greenlight.run(["orca", "worktree", "ps"])
assert ran.call_count == 1
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="502 Bad Gateway")) as ran, mock.patch.object(greenlight.time, "sleep"), \
        contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "mr", "merge", "1"])
assert ran.call_count == 1
assert greenlight.is_rate_limited("HTTP 429") and greenlight.is_rate_limited("Too Many Requests")

# a 429 never widens a write's tries=1: after it, a 5xx or a timeout (the write may have landed) is not resent
greenlight._backoff["spent"] = 0.0
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 429 Too Many Requests"),
                                                                    proc(1, err="502 Bad Gateway"), proc(0, out="dup")]) as ran, \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "-X", "POST", "projects/1/merge_requests/7/notes"], tries=1)
assert ran.call_count == 2, f"write resent after a 5xx that followed a 429: {ran.call_count} sends"
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 429"), subprocess.TimeoutExpired("glab", 1),
                                                                    proc(0, out="dup")]) as ran, \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(subprocess.TimeoutExpired):
    greenlight.run(["glab", "mr", "merge", "7"], tries=1)
assert ran.call_count == 2, "write resent after a timeout that followed a 429"
# ... and a 429 isn't one of a read's own tries: tries=3 still gets 3 transient tries around it
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 429")] + [proc(1, err="502 Bad Gateway")] * 3) as ran, \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "projects"], tries=3)
assert ran.call_count == 4

# "429" or "rate limit" inside a URL or a repo name isn't a rate limit (glab/gh echo the request URL)
for err in ("GET https://gitlab.example/api/v4/projects/1/merge_requests/429: 404 Not Found",
            "PUT https://gitlab.example/api/v4/projects/acme%2Frate-limiter/merge_requests/3/merge: 405 Method Not Allowed",
            "HTTP 404: Not Found (https://api.github.com/repos/acme/rate-limiter/pulls/429)"):
    assert not greenlight.is_rate_limited(err), err
for err in ("HTTP 429: Too Many Requests", "API rate limit exceeded for user ID 1.",
            "You have exceeded a secondary rate limit. Please wait a few minutes", "glab: 429 Too Many Requests",
            # go-gitlab (glab mr merge/view/update/note): "METHOD url: status message"
            "POST https://gitlab.com/api/v4/projects/1/merge_requests/3/merge: 429 failed to parse unknown error format: Retry later",
            "PUT https://gitlab.com/api/v4/projects/1/merge_requests/3: 429 {message: This endpoint has been requested too many times}"):
    assert greenlight.is_rate_limited(err), err
greenlight._backoff["spent"] = 0.0
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="POST https://gitlab.example/api/v4/projects/"
                                                                       "1/merge_requests/429/notes: 403 Forbidden")) as ran, \
        mock.patch.object(greenlight.time, "sleep") as slept, contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "-X", "POST", "projects/1/merge_requests/429/notes"], tries=1)
assert ran.call_count == 1 and not slept.called and greenlight._backoff["spent"] == 0.0
# ... nor does the URL pick the failure's class (it decides carry-forward vs an error row for a listing)
for err, want in (("GET https://gitlab.example/api/v4/projects/acme%2Flogin-service/merge_requests?state=opened: "
                   "503 Service Unavailable", "transient"),
                  ("GET https://gitlab.example/api/v4/projects/1/merge_requests/429: 404 Not Found", "not_found")):
    with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err=err)), mock.patch.object(greenlight.time, "sleep"):
        try:
            greenlight.run(["glab", "mr", "view", "1"])
            raise AssertionError("must fail")
        except RuntimeError as e:
            assert e._gl_class == want, (err, e._gl_class)
# names a forge CLI prints outside URLs don't pick the class either; an HTTP status does
for err, want in (("GraphQL: Could not resolve to a Repository with the name 'acme/login-service'. (repository)", "not_found"),
                  ("failed to merge merge request !429: 405 Method Not Allowed", "rejected"),
                  ("POST https://gitlab.com/api/v4/projects/1/merge_requests/3/merge: 405 {message: 405 Method Not Allowed}",
                   "rejected"),
                  ("HTTP 522: <none> (https://gitlab.com/api/v4/projects)", "transient"),
                  ("glab: 520 {message: 520 Origin Error}", "transient"), ("HTTP 408: Request Timeout", "timeout"),
                  # wording fallback: only is_rate_limited() may say rate_limit, never a name
                  ("ERROR: project acme/rate-limiter not found", "not_found"),
                  ("could not find merge request 429 in acme/api", "other"),
                  ("ERROR: project acme/token-svc not found", "not_found"),
                  ("http2: server sent GOAWAY and closed the connection; LastStreamID=1", "network"),
                  ("stream error: stream ID 3; INTERNAL_ERROR; received from peer", "network"),
                  ("HTTP 403: Forbidden (https://api.github.com/repos/acme/GOAWAY/pulls)", "auth"),
                  ("ERROR: project acme/GOAWAY not found", "not_found"),
                  ('no pull requests found for branch "fix-429"', "other"),
                  ("HTTP 404: Not Found (https://api.github.com/repos/acme/token-svc/pulls)", "not_found"),
                  ("HTTP 401: Bad credentials (https://api.github.com/graphql)", "auth"),
                  # gh offline prints only this (the DNS error stays in debug output); Go's dropped connection is a bare EOF
                  ("error connecting to api.github.com\ncheck your internet connection or https://githubstatus.com", "network"),
                  ('Get "https://gitlab.com/api/v4/projects/1/merge_requests": EOF', "network"),
                  # only space-free quoted names go: a contraction or a quoted message keeps its words
                  ("couldn't connect: connection refused; you're offline", "network"),
                  ('error: "rate limit exceeded"', "rate_limit"),
                  # a prompt or a config parser's EOF isn't the network; a 4xx is the forge answering "no"
                  ("could not prompt: EOF", "other"), ("error: EOF while parsing config.yml", "other"),
                  ("error parsing config: EOF", "other"), ("failed to read configuration: EOF", "other"),
                  ('Get "https://gitlab.com/api/v4/projects/1/merge_requests": read tcp 10.0.0.2:5123->1.2.3.4:443: EOF', "network"),
                  ("Post https://api.github.com/graphql: EOF", "network"),
                  ('HTTP 400: Bad Request {"error":"invalid_grant"}', "auth"),
                  ("HTTP 410: Gone (https://api.github.com/repos/o/r/pulls)", "rejected"),
                  ("HTTP 400: Bad Request", "rejected")):
    assert greenlight.forge_class(err) == want, (err, greenlight.forge_class(err))
# a 520 (Cloudflare) on a read is retried like any 5xx; a write still isn't resent
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 520: <none>"), proc(0, out="ok")]) as ran, \
        mock.patch.object(greenlight.time, "sleep"):
    assert greenlight.run(["glab", "api", "projects"], tries=3) == "ok" and ran.call_count == 2
with mock.patch.object(greenlight.subprocess, "run", side_effect=[proc(1, err="HTTP 520: <none>"), proc(0, out="dup")]) as ran, \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "-X", "POST", "projects/1/merge_requests/2/notes"], tries=1)
assert ran.call_count == 1
# a 404 whose URL holds "/502/" isn't a transient failure to retry
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="GET https://gitlab.example/api/v4/projects/502/"
                                                                       "merge_requests: 404 Not Found")) as ran, \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "projects/502/merge_requests"], tries=3)
assert ran.call_count == 1
# the cmd span carries the final class: rate_limit when the 429s run out (not stderr's "other" wording)
spans = []


@contextlib.contextmanager
def capture_span(*a, **kw):
    spans.append(dict(kw))
    yield spans[-1]


greenlight._backoff["spent"] = 0.0
with mock.patch.object(greenlight.diag, "span", capture_span), mock.patch.object(greenlight.time, "sleep"), \
        mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="PUT https://gitlab.example/x: 429 {message: "
                                                                          "This endpoint has been requested too many times}")), \
        contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "mr", "merge", "3"])
assert spans[-1]["msg_class"] == "rate_limit", spans[-1]
greenlight._backoff["spent"] = 0.0
# ReDoS regression: URL_RE, REPO_PATH_RE, scrub(), forge_class(), and is_rate_limited() stay linear on large
# adversarial stderr bodies while still scrubbing real URLs and owner/repo paths accurately
assert "gitlab.example" not in greenlight.scrub("POST https://gitlab.example/acme/login-service: 404 Not Found")
assert "404 Not Found" in greenlight.scrub("POST https://gitlab.example/acme/login-service: 404 Not Found")
assert "acme/token-svc" not in greenlight.REPO_PATH_RE.sub(" ", "ERROR: project acme/token-svc not found")
assert "group/sub/repo.git" not in greenlight.REPO_PATH_RE.sub(" ", "missing (group/sub/repo.git)!")
assert len(greenlight.scrub("x" * (greenlight.SCRUB_MAX_CHARS + 5000))) == greenlight.SCRUB_MAX_CHARS
t0 = time.monotonic()
for blob in ("a" * 20000, "a-" * 10000, "a." * 10000, "a" * 50000):
    assert greenlight.URL_RE.sub(" ", blob) == blob
    assert greenlight.REPO_PATH_RE.sub(" ", blob) == blob
    assert len(greenlight.scrub(blob)) == greenlight.SCRUB_MAX_CHARS
    assert greenlight.forge_class(blob) == "other"
    assert not greenlight.is_rate_limited(blob)
elapsed = time.monotonic() - t0
assert elapsed < 1.0, f"ReDoS regression in scrub/forge_class/is_rate_limited: {elapsed:.3f}s"
print("429 backoff ok")


# ---- strict CLI args: --help prints usage and exits 0; unknown subcommands and flags exit 2 and never scan
def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(greenlight, "scan", side_effect=AssertionError("must not scan")), \
            mock.patch.object(greenlight.sys, "argv", ["greenlight.py", *argv]), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            greenlight.main()
        except SystemExit as e:
            return e.code, out.getvalue(), err.getvalue()
    return None, out.getvalue(), err.getvalue()


for flag in ("--help", "-h", "help"):
    code, out, _ = cli(flag)
    assert code == 0 and "greenlight.py scan" in out and "--workspace" in out, (flag, code)
code, out, _ = cli("scan", "--help")
assert code == 0 and "greenlight.py report" in out
for argv in (("bogus",), ("--bogus",), ("scan", "--jsn"), ("report", "extra"), ("precheck", "--workspace", "x"),
             ("scan", "--workspace")):
    code, _, err = cli(*argv)
    assert code == 2 and "greenlight.py" in err, (argv, code, err)
assert "unknown subcommand 'bogus'" in cli("bogus")[2]
# a command that got too little says what it takes, where it used to end in an IndexError
for argv in (("note",), ("note", "ws-a"), ("history",), ("resolve",), ("signoff", "acme/x", "7")):
    code, _, err = cli(*argv)
    assert code == 2 and f"usage: greenlight.py {argv[0]} <" in err, (argv, code, err)


# an empty scan says what to do next, and a scan gh refused says which sign-in it needs, without a traceback
def empty_scan(repos):
    out = io.StringIO()
    with mock.patch.object(greenlight, "scan", return_value={"rows": []}), mock.patch("ade_basement.saved", return_value=repos), \
            mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan"]), contextlib.redirect_stdout(out):
        greenlight.main()
    return out.getvalue()


assert "repos add" in empty_scan([]) and "wt switch --create" in empty_scan(["/r"])
_no_err = "To get started with GitHub CLI, please run:  gh auth login\nAlternatively, populate the GH_TOKEN environment variable"
_no = greenlight._cmd_error(f"gh pr list -R acme/x: {_no_err}", tool="gh", msg_class="auth", rc=4, err=_no_err)
_err, _hook = io.StringIO(), sys.excepthook
try:
    with mock.patch.object(greenlight, "scan", side_effect=_no), mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan"]):
        greenlight.main()
    raise AssertionError("a refused scan must still fail")
except RuntimeError as e:
    greenlight.diag.install("greenlight")
    with contextlib.redirect_stderr(_err):
        sys.excepthook(type(e), e, e.__traceback__)
finally:
    sys.excepthook = _hook
    (greenlight.STATE / "scan_error.json").unlink(missing_ok=True)
assert _err.getvalue() == ("scan failed (GitHub sign-in needed; run gh auth login, then scan again): "
                           "To get started with GitHub CLI, please run:  gh auth login\n"), _err.getvalue()
assert greenlight.scan_args([]) == ("scan", {"json": False, "workspace": None, "fresh": False})
assert greenlight.scan_args(["--json"]) == ("scan", {"json": True, "workspace": None, "fresh": False})  # bare flags still mean scan
assert greenlight.scan_args(["scan", "--workspace", "."]) == ("scan", {"json": False, "workspace": ".", "fresh": False})
assert greenlight.scan_args(["scan", "--ws=abc", "--fresh", "--json"]) == ("scan", {"json": True, "workspace": "abc", "fresh": True})
assert greenlight.scan_args(["precheck"])[0] == "precheck" and greenlight.scan_args(["report"])[0] == "report"

# scan --workspace reaches scan() as workspace=..., and a name that matches nothing exits 2, not a scan failure note
calls = []
with mock.patch.object(greenlight, "scan", side_effect=lambda **kw: calls.append(kw) or {"rows": []}), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan", "--workspace", "ws-a", "--fresh"]), \
        contextlib.redirect_stdout(io.StringIO()):
    greenlight.main()
assert calls == [{"save": True, "workspace": "ws-a", "reuse": False}]
with mock.patch.object(greenlight, "scan", side_effect=greenlight.WorkspaceNotFound("nope")), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "scan", "--workspace", "nope"]), \
        contextlib.redirect_stderr(io.StringIO()):
    try:
        greenlight.main()
        raise AssertionError("must exit")
    except SystemExit as e:
        assert e.code == 2
assert not (STATE / "scan_error.json").exists()

# report --workspace (orchestrate.py's micro-tick): rescans just that one; a workspace gone since renders last.json, exit 0
assert greenlight.SCAN_WORKSPACE
assert greenlight.scan_args(["report", "--workspace", "/w"]) == ("report", {"json": False, "workspace": "/w", "fresh": False})
calls = []
with mock.patch.object(greenlight, "scan", side_effect=lambda **kw: calls.append(kw) or {"rows": []}), \
        mock.patch.object(greenlight, "report", return_value="<html>"), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "report", "--workspace", "/w"]), \
        contextlib.redirect_stdout(io.StringIO()):
    greenlight.main()
assert calls == [{"save": True, "workspace": "/w", "reuse": True}]
had_last = (STATE / "last.json").exists()
prior_last = (STATE / "last.json").read_text() if had_last else None
(STATE / "last.json").write_text(json.dumps({"rows": [], "scan_id": "s0"}))
seen = []
with mock.patch.object(greenlight, "scan", side_effect=greenlight.WorkspaceNotFound("gone")), \
        mock.patch.object(greenlight, "report", side_effect=lambda res: seen.append(res) or "<html>"), \
        mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "report", "--workspace", "/gone"]), \
        contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
    greenlight.main()  # no SystemExit
assert seen == [{"rows": [], "scan_id": "s0"}]
if had_last:
    (STATE / "last.json").write_text(prior_last)
else:
    (STATE / "last.json").unlink()
print("cli ok")


# ---- a fake GitLab with two projects and three workspaces
def wt(name, project_repo, branch, linked=None):
    return {"worktreeId": f"id-{name}", "displayName": name, "path": os.path.join(str(STATE), "wt", name), "repoId": project_repo,
            "branch": f"refs/heads/{branch}", "comment": f"Merge !{linked}: {name}" if linked else "", "linkedGitLabMR": linked,
            "agents": []}


WTS = [wt("ws-a", "r1", "feat-a", 1), wt("ws-b", "r1", "feat-b", 2), wt("ws-c", "r2", "feat-c", 3)]
FULL = [{"id": "r1", "repoId": "r1", "projectId": "git:gitlab.com/acme/widgets"},
        {"id": "r2", "repoId": "r2", "projectId": "git:gitlab.com/acme/gadgets"}]
for w in WTS:
    os.makedirs(w["path"], exist_ok=True)


def fake_orca(*a, **kw):
    if a[:2] == ("worktree", "ps"):
        return {"worktrees": WTS}
    if a[:2] == ("worktree", "list"):
        return {"worktrees": FULL}
    return {"terminals": []}


def mk_mr(iid, project, **kw):
    return {"iid": iid, "state": "opened", "title": f"MR {iid}", "web_url": f"https://gitlab.com/{project}/-/merge_requests/{iid}",
            "author": {"username": "octo"}, "draft": False, "has_conflicts": False, "assignees": [], "reviewers": [],
            "milestone": None, "head_pipeline": {"id": 9, "status": "success", "web_url": "u"}, "blocking_discussions_resolved": True,
            "detailed_merge_status": "mergeable", "_discussions": [], "_approved_by": ["alice"], "sha": f"sha{iid}",
            "source_branch": f"feat-{'abc'[iid - 1]}", "target_branch": "main", "updated_at": "2026-11-30T00:00:00Z"} | kw


FORGE = {"acme/widgets": {1: mk_mr(1, "acme/widgets"), 2: mk_mr(2, "acme/widgets")}, "acme/gadgets": {3: mk_mr(3, "acme/gadgets")}}
DOWN = set()  # projects whose listing fails
DOWN_CLASS = {}  # ...and how (default: a transient 503)
details_calls = []


def fake_gl_all(path):
    proj = next(p for p in FORGE if greenlight.pid(p) in path)
    if proj in DOWN:
        raise greenlight._cmd_error(f"glab api {path}: 503 Service Unavailable", tool="glab",
                                    msg_class=DOWN_CLASS.get(proj, "transient"), rc=1, err="503")
    assert "merge_requests?state=opened" in path, path
    return [{k: m[k] for k in ("iid", "source_branch", "updated_at", "sha", "detailed_merge_status", "has_conflicts", "draft")}
            for m in FORGE[proj].values()]


def fake_details(project, iid, forge="gitlab"):
    details_calls.append((project, iid))
    return json.loads(json.dumps(FORGE[project][iid]))


@contextlib.contextmanager
def fake_forge():
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca), \
            mock.patch.object(greenlight, "gl_all", side_effect=fake_gl_all), \
            mock.patch.object(greenlight, "mr_details", side_effect=fake_details), \
            mock.patch.object(greenlight, "gl", side_effect=AssertionError("no per-branch lookups expected")), \
            mock.patch.object(greenlight, "release_milestone", return_value=None), \
            mock.patch.object(greenlight.lifestage, "blocks", return_value={}):
        yield


def rows_by_name(res):
    return {r["name"]: r for r in res["rows"]}


# ---- updated_at cache: an unchanged MR reuses its details; a change, a live pipeline, the TTL or the Nth scan refetch
reset_state()
with fake_forge():
    first = greenlight.scan(save=False)
    assert sorted(details_calls) == [("acme/gadgets", 3), ("acme/widgets", 1), ("acme/widgets", 2)]
    details_calls.clear()
    again = greenlight.scan(save=False)
    assert details_calls == [], "nothing changed: every MR's details come from the cache"
    assert {n: r["mr"]["sha"] for n, r in rows_by_name(again).items()} == {n: r["mr"]["sha"] for n, r in rows_by_name(first).items()}
    FORGE["acme/widgets"][2]["updated_at"] = "2026-11-30T01:00:00Z"
    FORGE["acme/widgets"][2]["title"] = "MR 2 renamed"
    res = greenlight.scan(save=False)
    assert details_calls == [("acme/widgets", 2)] and rows_by_name(res)["ws-b"]["mr"]["title"] == "MR 2 renamed"
    details_calls.clear()
    FORGE["acme/gadgets"][3]["head_pipeline"] = {"id": 10, "status": "running", "web_url": "u"}
    FORGE["acme/gadgets"][3]["updated_at"] = "2026-11-30T02:00:00Z"
    greenlight.scan(save=False)
    details_calls.clear()
    greenlight.scan(save=False)
    assert details_calls == [("acme/gadgets", 3)], "a running pipeline changes without updated_at: never served from cache"
    FORGE["acme/gadgets"][3]["head_pipeline"] = {"id": 10, "status": "success", "web_url": "u"}
    details_calls.clear()
    greenlight.scan(save=False)  # caches the finished pipeline
    cache = json.loads((STATE / "mr_cache.json").read_text())
    for e in cache["mrs"].values():
        e["at"] -= 10_000  # older than the TTL
    (STATE / "mr_cache.json").write_text(json.dumps(cache))
    details_calls.clear()
    greenlight.scan(save=False)
    assert len(details_calls) == 3, "past the TTL every MR is refetched"
    # every Nth full scan ignores the cache: approvals that don't bump updated_at are never missed for long
    c = greenlight.MrCache(full_scan=True, ttl=600, every=3)
    scans = c.scans
    details_calls.clear()
    with mock.patch.dict(greenlight.CONFIG, {"mr_cache_full_every": 3}):
        for _ in range(3):
            greenlight.scan(save=False)
    assert len(details_calls) == 3, ("one of three scans refetched all three MRs", details_calls, scans)
cache = greenlight.MrCache(full_scan=False, ttl=600, every=0)
assert cache.get("gitlab", "p", 1, None) is None, "no fingerprint, no cache"
cache.put("gitlab", "p", 1, ["gitlab", "t"], {"state": "opened", "head_pipeline": {"status": "pending"}})
assert cache.get("gitlab", "p", 1, ["gitlab", "t"]) is None, "a pending pipeline isn't cached"
cache.put("gitlab", "p", 1, ["gitlab", "t"], {"state": "opened", "head_pipeline": {"status": "success"}, "x": [1]})
hit = cache.get("gitlab", "p", 1, ["gitlab", "t"])
hit["x"].append(2)
assert cache.get("gitlab", "p", 1, ["gitlab", "t"])["x"] == [1], "hits are copies"
assert cache.get("gitlab", "p", 1, ["gitlab", "other"]) is None
assert greenlight.mr_fingerprint({"updatedAt": "t", "headRefOid": "s"})[0] == "github"
assert greenlight.mr_fingerprint({"iid": 1}) is None
# GitHub's updatedAt doesn't move when a review lands or the base branch changes: those are in its fingerprint
_gh = {"updatedAt": "t", "headRefOid": "s", "isDraft": False, "baseRefName": "main", "reviewDecision": "REVIEW_REQUIRED"}
for field, val in (("reviewDecision", "APPROVED"), ("baseRefName", "develop")):
    assert greenlight.mr_fingerprint(_gh | {field: val}) != greenlight.mr_fingerprint(_gh), field
with mock.patch.object(greenlight, "gh", return_value=[]) as _listing:
    greenlight.gh_open_prs("acme/widgets")
assert "reviewDecision" in _listing.call_args.args[-1].split(",")
# mergeStateStatus times out 500-PR listings, so it isn't listed: a GitHub entry is reused for GITHUB_CACHE_TTL at most
_ghc = greenlight.MrCache(full_scan=False, ttl=600, every=0)
_ghc.put("github", "o/r", 1, ["github", "t"], {"state": "opened", "head_pipeline": {"status": "success"}})
_ghc.put("gitlab", "o/r", 1, ["gitlab", "t"], {"state": "opened", "head_pipeline": {"status": "success"}})
for _k in _ghc.entries:
    _ghc.entries[_k]["at"] = time.time() - greenlight.GITHUB_CACHE_TTL - 1
assert _ghc.get("github", "o/r", 1, ["github", "t"]) is None and _ghc.get("gitlab", "o/r", 1, ["gitlab", "t"]) is not None
# ... and a failed GitHub run can be re-run without touching the listing: failed CI is never cached there
_failed = {"state": "opened", "head_pipeline": {"status": "failed"}}
assert greenlight.mr_reusable(_failed, "gitlab") and not greenlight.mr_reusable(_failed, "github")
assert greenlight.MrCache(full_scan=False, ttl=0).refresh, "ttl 0 turns the cache off"
print("mr cache ok")

# ---- a full scan's span records the MR cache's hits and misses (scan_cli's span dict is still empty, so falsy, when _scan fills it)
reset_state()
greenlight.diag.path().unlink(missing_ok=True)
with fake_forge():
    greenlight.scan_cli("scan")
    greenlight.scan_cli("scan")
_scans = [json.loads(x) for x in greenlight.diag.path().read_text().splitlines() if json.loads(x).get("kind") == "scan"]
assert [(e.get("mr_cache_hits"), e.get("mr_cache_misses")) for e in _scans] == [(0, 3), (3, 0)], _scans
print("scan span mr cache ok")

# ---- single-workspace scan: only that row is rescanned and merged; scan_id, ts and the other rows stay
reset_state()
with fake_forge():
    full = greenlight.scan(save=True)
    saved = json.loads((STATE / "last.json").read_text())
    assert {r["name"] for r in saved["rows"]} == {"ws-a", "ws-b", "ws-c"}
    before = rows_by_name(saved)
    FORGE["acme/widgets"][2] |= {"title": "MR 2 pushed", "sha": "sha2b", "updated_at": "2026-11-30T03:00:00Z"}
    details_calls.clear()
    with mock.patch.object(greenlight, "gl_all", side_effect=lambda path: (fake_gl_all(path), None)[0] if "widgets" in path
                           else (_ for _ in ()).throw(AssertionError("another project's listing"))):
        one = greenlight.scan(workspace=WTS[1]["path"])
    assert details_calls == [("acme/widgets", 2)], details_calls
    assert [r["name"] for r in one["rows"]] == ["ws-b"] and one["rows"][0]["mr"]["sha"] == "sha2b"
    merged = json.loads((STATE / "last.json").read_text())
    after = rows_by_name(merged)
    assert merged["scan_id"] == saved["scan_id"] and merged["ts"] == saved["ts"] and merged["scan_started_ns"] == saved["scan_started_ns"]
    assert after["ws-a"] == before["ws-a"] and after["ws-c"] == before["ws-c"], "other rows untouched"
    assert after["ws-b"]["mr"]["sha"] == "sha2b" and after["ws-b"]["_scan_id"] == saved["scan_id"]
    assert after["ws-b"]["card"] == before["ws-b"]["card"], "its card key is the full scan's"
    assert [p["id"] for p in merged["row_patches"]] == ["id-ws-b"]
    assert (STATE / "scan_id").read_text().split()[0] == saved["scan_id"]
    # by name, by worktree id and from a directory inside the worktree
    os.makedirs(os.path.join(WTS[0]["path"], "sub"), exist_ok=True)
    for target in ("ws-a", "id-ws-a", os.path.join(WTS[0]["path"], "sub")):
        assert [r["name"] for r in greenlight.scan(workspace=target, save=False)["rows"]] == ["ws-a"], target
    for bad in ("nope", "", os.path.dirname(WTS[0]["path"])):
        try:
            greenlight.scan(workspace=bad, save=False)
            raise AssertionError(bad)
        except greenlight.WorkspaceNotFound:
            pass
    # a full scan that started before the one-row refresh can't put the older facts back
    stale_full = {**full, "scan_started_ns": merged["row_patches"][0]["started_ns"] - 1}
    stale_full["rows"] = [r | ({"mr": r["mr"] | {"sha": "sha2"}} if r["name"] == "ws-b" else {}) for r in full["rows"]]
    prev = json.loads((STATE / "last.json").read_text())
    prev["scan_started_ns"] = stale_full["scan_started_ns"] - 1  # the file's own full scan is older still
    (STATE / "last.json").write_text(json.dumps(prev))
    assert greenlight.keep(stale_full)
    kept = json.loads((STATE / "last.json").read_text())
    assert rows_by_name(kept)["ws-b"]["mr"]["sha"] == "sha2b" and [p["id"] for p in kept["row_patches"]] == ["id-ws-b"]
    # a full scan that started after it supersedes the patch
    greenlight.scan(save=True)
    newer = json.loads((STATE / "last.json").read_text())
    assert newer["row_patches"] == [] and rows_by_name(newer)["ws-b"]["mr"]["sha"] == "sha2b"
    # nothing to merge into yet: the first scan is a full one
    (STATE / "last.json").unlink()
    res = greenlight.scan(workspace="ws-a")
    assert {r["name"] for r in json.loads((STATE / "last.json").read_text())["rows"]} == {"ws-a", "ws-b", "ws-c"}
# report --workspace (every micro-tick) merges one row but still writes the whole report
with fake_forge(), mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "report", "--workspace", "ws-a"]), \
        contextlib.redirect_stdout(io.StringIO()):
    greenlight.main()
html = (STATE / "report.html").read_text()
assert all(n in html for n in ("ws-a", "ws-b", "ws-c")), "report.html lost the workspaces that weren't rescanned"
print("workspace scan ok")

# ---- one project's listing fails: its rows keep their last good state, flagged _stale_forge, never acted on
reset_state()
FORGE["acme/gadgets"][3] |= {"draft": True}
with fake_forge():
    good = greenlight.scan(save=True)
    prev_c = rows_by_name(good)["ws-c"]
    assert prev_c["next"].get("cmd"), "the draft MR's next step has a command (mark ready)"
    DOWN.add("acme/gadgets")
    details_calls.clear()
    res = greenlight.scan(save=True)
    by = rows_by_name(res)
    assert ("acme/gadgets", 3) not in details_calls
    assert by["ws-c"]["_stale_forge"] is True and by["ws-c"]["_stale_class"] == "transient"
    assert by["ws-c"]["mr"] == prev_c["mr"] and by["ws-c"]["next"]["owner"] == prev_c["next"]["owner"]
    assert "cmd" not in by["ws-c"]["next"] and "cmd" not in (by["ws-c"].get("_base_next") or {})
    assert not by["ws-a"].get("_stale_forge") and not by["ws-b"].get("_stale_forge")
    # a workspace in the down project with no earlier row is an error row, still flagged
    (STATE / "last.json").unlink()
    res = greenlight.scan(save=False)
    c = rows_by_name(res)["ws-c"]
    assert c["_stale_forge"] and c["mr"] is None and c["next"]["step"] == "error" and "couldn't list" in c["next"]["action"]
    # every project down: the forge is down for this scan, and the scan still fails (precheck exits 2, scan_error.json)
    DOWN.add("acme/widgets")
    try:
        greenlight.scan(save=False)
        raise AssertionError("must raise")
    except RuntimeError as e:
        assert e._gl_class == "transient"
    DOWN.clear()
    # a lasting failure (404, auth) isn't a blip: no silent carry-forward, an owner-`me` error row says why; the full
    # scan still prunes the MR cache, except for the project it couldn't list
    greenlight.scan(save=True)
    cached = json.loads((STATE / "mr_cache.json").read_text())
    assert "gitlab:acme/gadgets#3" in cached["mrs"], sorted(cached["mrs"])
    cached["mrs"]["gitlab:acme/widgets#99"] = cached["mrs"]["gitlab:acme/widgets#1"]  # an MR no longer listed open
    (STATE / "mr_cache.json").write_text(json.dumps(cached))
    DOWN.add("acme/gadgets")
    DOWN_CLASS["acme/gadgets"] = "not_found"
    c = rows_by_name(greenlight.scan(save=True))["ws-c"]
    assert c["_stale_forge"] and c["mr"] is None and c["next"]["owner"] == "me" and "(not_found)" in c["next"]["action"], c["next"]
    mrs = json.loads((STATE / "mr_cache.json").read_text())["mrs"]
    assert "gitlab:acme/gadgets#3" in mrs and "gitlab:acme/widgets#99" not in mrs, sorted(mrs)
    # every repo 404s: not an outage (no "@gitlab-down: check your connection" ping, no failed scan), each row says why
    DOWN.update({"acme/widgets", "acme/gadgets"})
    DOWN_CLASS.update({"acme/widgets": "not_found", "acme/gadgets": "not_found"})
    with mock.patch.object(greenlight, "ping") as pinged:
        rows = greenlight.scan(save=True)["rows"]
    assert not pinged.called, pinged.call_args
    assert all(r["next"]["owner"] == "me" and "(not_found)" in r["next"]["action"] for r in rows), [r["next"] for r in rows]
    # ... but the push gate's one-workspace rescan still fails loudly (it must not treat a gone repo as "no MR")
    try:
        greenlight.scan(workspace="ws-a", save=False)
        raise AssertionError("a --workspace scan of a repo it can't list must raise")
    except RuntimeError as e:
        assert e._gl_class == "not_found"
    # every local forge slot busy: this machine's queue, not "@gitlab-down"; the rows ride it out stale
    DOWN_CLASS.update({"acme/widgets": "busy", "acme/gadgets": "busy"})
    with mock.patch.object(greenlight, "ping") as pinged:
        rows = greenlight.scan(save=False)["rows"]
    assert not pinged.called and all(r["_stale_forge"] and r["_stale_class"] == "busy" for r in rows)
    # mixed: one repo 404s and the login is gone for the other: the scan fails (and pings) as auth, not as the 404
    DOWN_CLASS.update({"acme/gadgets": "not_found", "acme/widgets": "auth"})
    with mock.patch.object(greenlight, "ping") as pinged:
        try:
            greenlight.scan(save=False)
            raise AssertionError("must raise")
        except RuntimeError as e:
            assert e._gl_class == "auth", e._gl_class
    assert "sign-in needed" in pinged.call_args.args[0], pinged.call_args
    DOWN.clear(), DOWN_CLASS.clear()
# an open @gitlab-down resolves only once GitLab answered (a listing, or a 404): busy local slots prove nothing
_pairs = [("gitlab", "acme/widgets"), ("gitlab", "acme/gadgets")]
for failed, resolves in (({p: "busy" for p in _pairs}, False), ({_pairs[0]: "busy"}, True),
                         ({p: "not_found" for p in _pairs}, True), ({p: "other" for p in _pairs}, False),
                         ({p: "missing" for p in _pairs}, False), ({p: "rejected" for p in _pairs}, True),
                         ({_pairs[0]: "not_found", _pairs[1]: "network"}, True)):
    with mock.patch.object(greenlight, "pinged", return_value={"@gitlab-down": {}}), \
            mock.patch.object(greenlight, "resolve") as resolved, mock.patch.object(greenlight, "ping"):
        greenlight._sync_forge_outage_pings(_pairs, failed)
    assert resolved.called == resolves, (failed, resolved.call_args)
# ... and no fresh outage ping when one repo answered 404 while another's connection failed; auth still pings
for failed, pings in (({_pairs[0]: "not_found", _pairs[1]: "network"}, False), ({p: "network" for p in _pairs}, True),
                      ({_pairs[0]: "not_found", _pairs[1]: "auth"}, True), ({p: "missing" for p in _pairs}, True)):
    with mock.patch.object(greenlight, "pinged", return_value={}), mock.patch.object(greenlight, "ping") as pinged:
        greenlight._sync_forge_outage_pings(_pairs, failed)
    assert pinged.called == pings, (failed, pinged.call_args)
# the full scan agrees with the ping: a 404 beside a network failure means GitLab answered, so per-row results, no raise
def _raise(e):
    raise e


_lists = {"gadgets": greenlight._cmd_error("x: 404", tool="glab", msg_class="not_found", rc=1),
          "widgets": greenlight._cmd_error("x: net", tool="glab", msg_class="network")}
with mock.patch.object(greenlight, "gl_all", side_effect=lambda path, *a, **kw: _raise(next(v for k, v in _lists.items() if k in path))), \
        mock.patch.object(greenlight, "ping"):
    _failed = greenlight.list_projects(set(_pairs), notify=True)[4]  # keyed by project: the two listings run in parallel
assert _failed == {("gitlab", "acme/gadgets"): "not_found", ("gitlab", "acme/widgets"): "network"}, _failed
# one repo failing alone with a "blip" for longer than stale_forge_max_secs stops showing old facts: an error row says so
_prev = {"mr": {"iid": 1}, "next": {"step": "merge", "owner": "greenlight", "action": "merge"}}
assert greenlight._carry_forward(_prev, "timeout") is _prev
_old = _prev | {"_stale_forge": True, "_stale_class": "timeout", "_stale_seen": int(time.time()) - 60,
                "_stale_since": int(time.time()) - greenlight.STALE_FORGE_MAX_SECS - 60}  # a blip carried this long
assert greenlight._carry_forward(_old, "timeout") is None and greenlight._carry_forward(_old, "timeout", True) is _old
_row = {"id": "x", "forge": "gitlab", "agent": {"state": "none"}, "name": "x", "project": "acme/widgets"}
_carried = greenlight.stale_forge_row(_row, _prev, "timeout", since=greenlight._alone_since(_prev))
assert _carried["_stale_since"] > 0 and _carried["mr"] == {"iid": 1}
assert greenlight._alone_since(_old) == _old["_stale_since"]  # kept across scans, not restarted
_err = greenlight.stale_forge_row(_row, greenlight._carry_forward(_old, "timeout"), "timeout", since=greenlight._alone_since(_old))
assert _err["next"]["owner"] == "me" and _err["mr"] is None and _err["_stale_since"] == _old["_stale_since"], _err
# an error row is never carried (its diagnosis is rebuilt from this failure), and its action is stable (it keys the ping)
_again = greenlight.stale_forge_row(_row, greenlight._carry_forward(_err, "transient"), "transient", since=greenlight._alone_since(_err))
assert _again["next"]["step"] == "error" and _again["_stale_class"] == "transient" and _again["_stale_since"] == _old["_stale_since"]
assert _again["_stale_lasting"]  # failing alone past the bound: the owner is asked
assert _again["next"]["action"] == _err["next"]["action"]  # the class flipped (timeout -> transient): same ping key
assert greenlight.stale_forge_row(_row, None, "transient", since=_err["_stale_since"])["next"]["action"] == _again["next"]["action"]
# time the whole forge spent down doesn't age a repo: the first blip after an outage is still just a blip
_down = greenlight.stale_forge_row(_row, _old, "auth", since=greenlight._alone_since(_old, True), down=True)
assert _down["mr"] == {"iid": 1} and _down["_stale_down"] and greenlight._alone_since(_down) is None
assert greenlight._carry_forward(_down, "rate_limit") is _down
# ... nor does an earlier lasting failure (a 404 error row) age the next blip
_gone = greenlight.stale_forge_row(_row, None, "not_found", since=int(time.time()) - 7200)
assert greenlight._alone_since(_gone) is None and _gone["_stale_lasting"]  # a 404 won't clear by itself: asked at once
# normal scheduled cadences (10 min, 30 min default, 60 min slowest preset) keep the clock running and trip stale_forge_max_secs
for _cadence in (600, 1800, 3600):
    _since = int(time.time()) - max(greenlight.STALE_FORGE_MAX_SECS + 60, _cadence)
    _sched = _old | {"_stale_since": _since, "_stale_seen": int(time.time()) - _cadence}
    assert greenlight._alone_since(_sched) == _since, _cadence
    assert greenlight._carry_forward(_sched, "timeout") is None, _cadence
# hours with no scan at all (asleep, automation paused) restart an unescalated blip's clock
assert greenlight._alone_since(_old | {"_stale_seen": int(time.time()) - 8 * 3600}) is None
assert greenlight._carry_forward(_old | {"_stale_seen": int(time.time()) - 8 * 3600}, "timeout") is not None
# an already-lasting error row isn't downgraded back to non-lasting after sleep
_slept_err = _err | {"_stale_seen": int(time.time()) - 8 * 3600}
assert greenlight._alone_since(_slept_err) == _err["_stale_since"]
assert greenlight.stale_forge_row(_row, None, "timeout", since=greenlight._alone_since(_slept_err)).get("_stale_lasting")
# pre-upgrade last.json rows without _stale_seen keep their failure clock even when failing longer than the idle gap
_legacy = _prev | {"_stale_forge": True, "_stale_class": "timeout",
                   "_stale_since": int(time.time()) - greenlight.STALE_IDLE_GAP_SECS - 3600}
assert greenlight._alone_since(_legacy) == _legacy["_stale_since"]
assert greenlight._carry_forward(_legacy, "timeout") is None
# a first blip with nothing to carry (a new workspace) is an error row, but nobody is asked until it lasts
_first = greenlight.stale_forge_row(_row, None, "rate_limit")
assert _first["next"]["step"] == "error" and not _first.get("_stale_lasting")
# nor while its whole forge is down (the outage ping speaks for it), however long
assert not greenlight.stale_forge_row(_row, None, "network", since=int(time.time()) - 7200, down=True).get("_stale_lasting")
# a listing exception that didn't come from glab/gh (a code bug, unparseable output) is "local": asked at once
with mock.patch.object(greenlight, "gl_all", side_effect=ValueError("Expecting value: line 1 column 1")), \
        mock.patch.object(greenlight, "ping"):
    assert greenlight.list_projects({("gitlab", "acme/a"), ("gitlab", "acme/b")}, notify=True)[4] == \
        {("gitlab", "acme/a"): "local", ("gitlab", "acme/b"): "local"}
assert greenlight.stale_forge_row(_row, None, "local")["_stale_lasting"]
# down is judged per forge: GitLab's login expired while GitHub listed fine (or 404'd) keeps GitLab's rows' facts
_two = {("gitlab", "acme/widgets"), ("github", "acme/site")}
assert greenlight.down_forges(_two, {("gitlab", "acme/widgets"): "auth"}) == {"gitlab"}
assert greenlight.down_forges(_two, {("gitlab", "acme/widgets"): "auth", ("github", "acme/site"): "not_found"}) == {"gitlab"}
assert greenlight._carry_forward({"mr": {"iid": 1}}, "auth", True) == {"mr": {"iid": 1}}
# an auth failure on some repos only (a token renewed mid-scan) rides the 30-minute clock like a blip; a 404 doesn't
assert greenlight._carry_forward({"mr": {"iid": 1}}, "auth", False) == {"mr": {"iid": 1}}
assert greenlight._carry_forward({"mr": {"iid": 1}}, "not_found", False) is None
assert not greenlight.stale_forge_row(_row, None, "auth").get("_stale_lasting")  # quiet until it lasts
with mock.patch.object(greenlight, "gl_all", side_effect=greenlight._cmd_error("x: 401", tool="glab", msg_class="auth", rc=1)), \
        mock.patch.object(greenlight, "gh_open_prs", side_effect=greenlight._cmd_error("x: 404", tool="gh", msg_class="not_found", rc=1)), \
        mock.patch.object(greenlight, "ping"):
    _failed = greenlight.list_projects(_two, notify=True)[4]  # GitHub answered: not every forge is down, so no raise
assert _failed == {("gitlab", "acme/widgets"): "auth", ("github", "acme/site"): "not_found"}, _failed
# glab off PATH is "missing" (this machine), never "not_found" (a gone repo): rows ride it out, the scan says so
with mock.patch.object(greenlight.subprocess, "run", side_effect=FileNotFoundError(2, "No such file or directory")):
    try:
        greenlight.run(["glab", "api", "projects"])
        raise AssertionError("must fail")
    except RuntimeError as e:
        assert e._gl_class == "missing", e._gl_class
assert "missing" in greenlight.RETRYABLE_FORGE_CLASSES and "missing" in greenlight.FORGE_OUTAGE_CLASSES
# ... but a cwd that no longer exists (a worktree removed mid-run) is not a missing CLI
try:
    greenlight.run(["glab", "mr", "create"], cwd=os.path.join(STATE, "gone-worktree"))
    raise AssertionError("must fail")
except RuntimeError as e:
    assert e._gl_class != "missing", e._gl_class
# a one-workspace scan that can't read its repo fails, but leaves the dashboard footer (scan_error.json) alone
(STATE / "scan_error.json").unlink(missing_ok=True)
with mock.patch.object(greenlight, "scan", side_effect=greenlight._cmd_error("glab: 404", tool="glab", msg_class="not_found")):
    with contextlib.suppress(RuntimeError):
        greenlight.scan_cli("scan", workspace="ws-a")
    assert not (STATE / "scan_error.json").exists()
    with contextlib.suppress(RuntimeError):
        greenlight.scan_cli("scan")
    assert (STATE / "scan_error.json").exists(), "a full scan's failure still reaches the footer"
(STATE / "scan_error.json").unlink(missing_ok=True)
import bughunt_diag  # noqa: E402
assert "busy" in bughunt_diag.TRANSIENT_CLASSES, "slot contention is transient, not a bug to file"

# orchestrate: a stale row is skipped in plan(), refused in act(), and never pinged about
stale_row = {"id": "id-x", "name": "x", "path": "/x", "project": "acme/gadgets", "forge": "gitlab", "goal": "Merge !3: x",
             "comment": "", "_stale_forge": True, "card": "x",
             "mr": {"iid": 3, "ref": "!3", "sha": "s"}, "agent": {"state": "none"},
             "next": {"step": "merge", "owner": "greenlight", "action": "merge", "cmd": ["glab", "mr", "merge", "3"]}}
with mock.patch.object(orchestrate, "keyed", side_effect=lambda rows, migrate=True: rows):
    acts = orchestrate.plan([stale_row], {"x": orchestrate.ws_state.blank("x")})
    assert acts == [{"ws": "x", "id": "id-x", "do": "skip",
                     "why": "forge listing failed this scan; the row is stale, so nothing is merged or dispatched"}], acts
    with mock.patch.object(orchestrate, "act_one", side_effect=AssertionError("must not act")), \
            mock.patch.object(greenlight, "orca", return_value={"worktrees": []}):
        done = orchestrate.act([stale_row], {}, [{"ws": "x", "id": "id-x", "do": "cmd", "cmd": stale_row["next"]["cmd"], "action": "merge"}])
    assert done and done[0].startswith("left x: its forge facts are stale"), done
with mock.patch.object(greenlight, "orca", return_value={"worktrees": []}), mock.patch.object(greenlight, "ping") as pinged:
    orchestrate.phase_me([stale_row | {"next": {"step": "merge", "owner": "me", "action": "merge?"}}], {})
assert not pinged.called
assert orchestrate.me_ping_skipped(stale_row)  # a carried blip: never asked about
_lasting = stale_row | {"next": {"step": "error", "owner": "me", "action": "greenlight couldn't list this repo's MRs (not_found)"},
                        "mr": None, "_mr_inconclusive": True, "_stale_lasting": True}
assert not orchestrate.me_ping_skipped(_lasting)  # a repo that stays unreadable: the owner hears about it
_blip = {k: v for k, v in _lasting.items() if k != "_stale_lasting"}
assert orchestrate.me_ping_skipped(_blip)  # a fresh 429 error row (nothing to carry) or a down forge's row: quiet
assert orchestrate.me_ping_skipped({"_card_error": True, "next": {"step": "error"}})
# a per-MR failure that won't clear by itself is asked about even when the card had an MR (_mr_inconclusive)
assert not orchestrate.me_ping_skipped({"_mr_inconclusive": True, "_stale_lasting": True, "next": {"step": "error"}})

# precheck: a stale actionable row doesn't wake a paid tick
with mock.patch.object(greenlight.sys, "argv", ["greenlight.py", "precheck"]), \
        mock.patch.object(greenlight, "scan", return_value={"rows": [stale_row]}), \
        mock.patch("adopt.plan", return_value={"create": []}), mock.patch("cleanup.scan", return_value=[]), \
        mock.patch("session_reaper.count_if_enabled", return_value=0), \
        contextlib.redirect_stdout(io.StringIO()):
    try:
        greenlight.main()
    except SystemExit as e:
        assert e.code == 1, e.code
# the dashboard never auto-runs a fix on a stale row (it would push on facts the forge didn't confirm this scan)
import dash  # noqa: E402
(STATE / "autorun.json").write_text(json.dumps({"widgets": {"conflicts": 0}}))
fixable = {"project": "acme/widgets", "forge": "gitlab", "name": "w", "path": "/x", "goal": "Merge !1: x",
           "mr": {"iid": 1, "state": "opened", "role": "author", "conflicts": True, "sha": "s", "ref": "!1", "target_branch": "main",
                  "source_branch": "b", "web_url": "u"}, "next": {"step": "no_conflicts", "owner": "agent", "action": "rebase"}}
assert [bool(m.get("auto")) for m in dash.moves(fixable)] == [True]
assert [bool(m.get("auto")) for m in dash.moves(fixable | {"_stale_forge": True})] == [False]
(STATE / "autorun.json").unlink()
print("stale forge ok")

# ---- single-flight: a scan queued behind another reuses its saved result instead of scanning again
reset_state()
assert not (STATE / "scan.done").exists()
with greenlight.scan_flight() as waited:
    assert waited is False
held = threading.Event()
release = threading.Event()


def leader(finish_scan=True):
    with (STATE / "scan.lock").open("a+") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        held.set()
        release.wait(5)
        if finish_scan:
            (STATE / "last.json").write_text(json.dumps({"scan_id": "lead", "rows": [{"id": "r"}]}))
            greenlight._mark_scan_done({"scan_id": "lead"})
        fcntl.flock(fh, fcntl.LOCK_UN)


t = threading.Thread(target=leader)
t.start()
held.wait(5)
threading.Timer(0.4, release.set).start()
with mock.patch.object(greenlight, "_scan", side_effect=AssertionError("must reuse the leader's scan")):
    got = greenlight.scan(save=True)
t.join()
assert got == {"scan_id": "lead", "rows": [{"id": "r"}]}

# not queued (no one else scanning): it scans, and doesn't reuse an old finished scan
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "mine", "rows": []}) as scanned:
    assert greenlight.scan(save=True)["scan_id"] == "mine"
assert scanned.call_count == 1
assert json.loads((STATE / "scan.done").read_text())["scan_id"] == "mine"
# scan_fresh_secs > 0 also reuses a scan that finished that recently
(STATE / "last.json").write_text(json.dumps({"scan_id": "mine", "rows": []}))
with mock.patch.dict(greenlight.CONFIG, {"scan_fresh_secs": 60}), \
        mock.patch.object(greenlight, "_scan", side_effect=AssertionError("fresh enough")):
    assert greenlight.scan(save=False)["scan_id"] == "mine"
# reuse=False (--fresh) waits for the leader but scans anyway
held.clear(), release.clear()
t = threading.Thread(target=leader)
t.start()
held.wait(5)
threading.Timer(0.3, release.set).start()
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "forced", "rows": []}) as scanned:
    assert greenlight.scan(save=True, reuse=False)["scan_id"] == "forced"
t.join()
assert scanned.call_count == 1
# a leader that didn't save (a precheck) leaves nothing to reuse: the waiter scans
held.clear(), release.clear()
(STATE / "scan.done").unlink()
t = threading.Thread(target=leader, args=(False,))
t.start()
held.wait(5)
threading.Timer(0.3, release.set).start()
with mock.patch.object(greenlight, "_scan", return_value={"scan_id": "own", "rows": []}) as scanned:
    assert greenlight.scan(save=True)["scan_id"] == "own"
t.join()
# the lock is released after a scan that raised
with mock.patch.object(greenlight, "_scan", side_effect=RuntimeError("boom")), contextlib.suppress(RuntimeError):
    greenlight.scan(save=True)
with (STATE / "scan.lock").open("a+") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises BlockingIOError if it was leaked
    fcntl.flock(fh, fcntl.LOCK_UN)
# a wedged leader: after `wait` seconds the waiter scans anyway
held.clear(), release.clear()
t = threading.Thread(target=leader, args=(False,))
t.start()
held.wait(5)
t0 = time.monotonic()
with greenlight.scan_flight(wait=0.3) as waited:
    assert waited is True and time.monotonic() - t0 < 3
release.set()
t.join()
# --workspace never takes the full-scan lock (a push isn't stuck behind a full scan)
with (STATE / "scan.lock").open("a+") as fh:
    fcntl.flock(fh, fcntl.LOCK_EX)
    with mock.patch.object(greenlight, "_scan", return_value={"rows": []}) as scanned:
        greenlight.scan(workspace="ws-a")
    assert scanned.call_args.kwargs["only"] == "ws-a"
    fcntl.flock(fh, fcntl.LOCK_UN)
# a precheck waits less for the lock: its wait plus its own scan must fit auto.py's 300 s precheck timeout
with mock.patch.object(greenlight, "scan", return_value={"rows": []}) as scanned:
    greenlight.scan_cli("precheck")
    assert scanned.call_args.kwargs["flight_wait"] == greenlight.PRECHECK_FLIGHT_WAIT < 300
    greenlight.scan_cli("scan")
    assert "flight_wait" not in scanned.call_args.kwargs  # scan()'s own 600 s default
print("single-flight ok")

# ---- forge calls from cleanup, audit and orchestrate go through greenlight.run()
with mock.patch.object(greenlight, "run", return_value='{"iid": 1}') as routed:
    p = cleanup.run(["glab", "api", "projects/x/merge_requests/1"])
    assert p.returncode == 0 and json.loads(p.stdout) == {"iid": 1}
    assert routed.call_args.kwargs["tries"] == 3
fail = greenlight._cmd_error("glab api x: 404 Not Found", tool="glab", msg_class="not_found", rc=1, err="404 Not Found")
with mock.patch.object(greenlight, "run", side_effect=fail):
    assert cleanup.run(["glab", "api", "x"], check=False).returncode == 1
    try:
        cleanup.run(["gh", "pr", "view", "1"])
        raise AssertionError("check=True raises")
    except RuntimeError as e:
        assert "404 Not Found" in str(e)
with mock.patch.object(greenlight, "run", side_effect=AssertionError("git isn't a forge call")), \
        mock.patch.object(cleanup.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "x", "")):
    assert cleanup.run(["git", "status"]).stdout == "x"

with mock.patch.object(greenlight, "run", return_value="{}") as routed:
    assert audit._run(["glab", "mr", "view", "1", "-R", "a/b", "-F", "json"]) == "{}"
    assert routed.call_args.kwargs["tries"] == 2, "reads retry a blip"
    audit._run(["glab", "api", "-X", "POST", "projects/x/notes", "-f", "body=hi"])
    assert routed.call_args.kwargs["tries"] == 1, "writes aren't re-sent on a 5xx"
    audit._run(["gh", "api", "graphql", "-f", "query=mutation($id:ID!){x}", "-f", "id=1"])
    assert routed.call_args.kwargs["tries"] == 1
with mock.patch.object(greenlight, "run", side_effect=fail):
    assert audit._run(["glab", "api", "x"]) is None
assert audit.forge_write(["glab", "mr", "merge", "1"]) and audit.forge_write(["gh", "pr", "create", "--draft"])
assert not audit.forge_write(["glab", "mr", "view", "1"]) and not audit.forge_write(["glab", "api", "-X", "GET", "x"])

with mock.patch.object(greenlight, "run", return_value="https://gitlab.com/a/b/-/merge_requests/9\n") as routed, \
        contextlib.redirect_stdout(io.StringIO()) as out:
    assert audit.create_draft_pr("/tmp", "a/b", "gitlab", "feat", "main", "T", "B") == 0
assert routed.call_args.args[0][:3] == ["glab", "mr", "create"] and routed.call_args.kwargs["cwd"] == "/tmp"
_mr = routed.call_args.args[0]
assert _mr[_mr.index("--description") + 1] == "B" and "--description-file" not in _mr, "glab has no --description-file: it refuses the whole command"
assert "merge_requests/9" in out.getvalue()
with mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("glab mr create --title T: boom", tool="glab", rc=3, err="boom")), \
        contextlib.redirect_stdout(io.StringIO()) as out:
    assert audit.create_draft_pr("/tmp", "a/b", "gitlab", "feat", "main", "T", "B") == 3
assert out.getvalue().strip() == "boom", "the tool's error, not the argv"

with mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
        mock.patch.object(audit, "check_merge_drift", return_value=None), \
        mock.patch.object(greenlight, "run", return_value="merged\n") as routed, contextlib.redirect_stdout(io.StringIO()):
    assert audit.checked_merge("gitlab", "a/b", "5", "main", "abc", "base1", ["glab", "mr", "merge", "5", "-R", "a/b", "--yes"]) == 0
assert routed.call_args.args[0][-2:] == ["--sha", "abc"]
with mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
        mock.patch.object(audit, "check_merge_drift", return_value=None), \
        mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("x: 405", tool="glab", rc=1, err="405 Method Not Allowed")), \
        contextlib.redirect_stdout(io.StringIO()):
    assert audit.checked_merge("gitlab", "a/b", "5", "main", "abc", "base1", ["glab", "mr", "merge", "5", "-R", "a/b", "--yes"]) == 1

with mock.patch.object(audit.subprocess, "run", return_value=proc(0, "", "note: fine")) as ran, contextlib.redirect_stdout(io.StringIO()) as out:
    audit.rescan(WTS[0]["path"])
assert out.getvalue() == ""
assert ran.call_args.args[0][-3:] == ["scan", "--workspace", os.path.realpath(WTS[0]["path"])], "the gate refreshes one row"
# a rescan that fails says so: the gate's refusal after it ("no principal goal") only speaks for the older scan
with mock.patch.object(audit.subprocess, "run", return_value=proc(1, "", "note\nscan failed (GitHub rate limited): GraphQL: limit\n")), \
        contextlib.redirect_stdout(io.StringIO()) as out:
    audit.rescan(WTS[0]["path"])
assert out.getvalue() == "audit: the rescan failed, so the older scan still stands: scan failed (GitHub rate limited): GraphQL: limit\n"
with mock.patch.object(audit.subprocess, "run", side_effect=subprocess.TimeoutExpired("scan", 600)), \
        contextlib.redirect_stdout(io.StringIO()) as out:
    audit.rescan()
assert out.getvalue() == "audit: the rescan failed, so the older scan still stands: TimeoutExpired\n"

with mock.patch.object(greenlight, "run", return_value="ok") as routed:
    orchestrate.TICK_LOCK_FD = 55
    try:
        assert orchestrate.run_cmd(["glab", "mr", "update", "1", "--ready"]) == (True, "ok")
    finally:
        orchestrate.TICK_LOCK_FD = None
assert routed.call_args.kwargs["pass_fds"] == (55,) and routed.call_args.kwargs.get("tries", 1) == 1
with mock.patch.object(greenlight, "run", side_effect=greenlight._cmd_error("glab mr merge 1: 409", tool="glab", rc=1, err="409 Conflict")):
    assert orchestrate.run_cmd(["glab", "mr", "merge", "1"]) == (False, "409 Conflict")
with mock.patch.object(greenlight, "run", side_effect=AssertionError("not a forge tool")), \
        mock.patch.object(orchestrate.subprocess, "run", return_value=proc(0, "fine", "")):
    assert orchestrate.run_cmd([sys.executable, "audit.py", "checked-merge"]) == (True, "fine")
print("routed forge calls ok")

# ---- cross-process forge concurrency cap (forge_slot): caps parallel forge calls and releases before retry sleep
reset_state()
active = {"cur": 0, "peak": 0}
active_lock = threading.Lock()


def slow_forge(*a, **kw):
    with active_lock:
        active["cur"] += 1
        active["peak"] = max(active["peak"], active["cur"])
    time.sleep(0.08)
    with active_lock:
        active["cur"] -= 1
    return proc(0, out="ok")


with mock.patch.dict(greenlight.CONFIG, {"forge_concurrency": 2}), \
        mock.patch.object(greenlight.subprocess, "run", side_effect=slow_forge):
    threads = [threading.Thread(target=greenlight.run, args=(["glab", "api", "projects"],)) for _ in range(5)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
assert active["peak"] <= 2, f"forge concurrency exceeded cap: {active['peak']}"

# retry sleep must NOT hold a concurrency slot: with cap=1, another call completes while the first is sleeping on 429
sleeping = threading.Event()
wake_sleep = threading.Event()
second_done = threading.Event()
call_n = {"n": 0}


def retry_then_ok(cmd, **kw):
    if cmd[-1] == "first":
        call_n["n"] += 1
        return proc(1, err="HTTP 429 Too Many Requests") if call_n["n"] == 1 else proc(0, out="first-ok")
    return proc(0, out="second-ok")


def controlled_sleep(_secs):
    sleeping.set()
    wake_sleep.wait(5)


with mock.patch.dict(greenlight.CONFIG, {"forge_concurrency": 1}), \
        mock.patch.object(greenlight.subprocess, "run", side_effect=retry_then_ok), \
        mock.patch.object(greenlight.time, "sleep", side_effect=controlled_sleep):
    res1 = []
    t1 = threading.Thread(target=lambda: res1.append(greenlight.run(["glab", "api", "first"])))
    t1.start()
    assert sleeping.wait(5), "first call never entered retry sleep"
    assert greenlight.run(["glab", "api", "second"]) == "second-ok"
    second_done.set()
    wake_sleep.set()
    t1.join(5)
assert res1 == ["first-ok"] and second_done.is_set()
# every slot held past the wait: the call never runs unthrottled; it tries SLOT_BUSY_TRIES times (no extra sleep, no
# 429 budget spent) and fails as "busy" (this machine's queue, never a forge outage), far inside auto.py's 300 s kill
held = []
greenlight._backoff["spent"] = 0.0
with mock.patch.dict(greenlight.CONFIG, {"forge_concurrency": 1}):
    held.append(greenlight._try_slot(STATE / "forge_slots", 1))
    assert held[0] is not None
    try:
        t0 = time.monotonic()
        with mock.patch.object(greenlight.subprocess, "run", return_value=proc(0, out="ran")) as ran, \
                mock.patch.object(greenlight.time, "sleep", wraps=time.sleep) as slept, \
                mock.patch.object(greenlight, "forge_slot", wraps=greenlight.forge_slot) as slots:
            greenlight.run(["glab", "api", "projects"], timeout=0.1)
        raise AssertionError("must not run without a slot")
    except RuntimeError as e:
        assert e._gl_class == "busy" and not ran.called, "ran without a forge slot"
        assert slots.call_count == greenlight.SLOT_BUSY_TRIES, slots.call_count
        assert "busy" in greenlight.RETRYABLE_FORGE_CLASSES and "busy" not in greenlight.FORGE_OUTAGE_CLASSES
        assert all(c.args[0] <= 0.05 for c in slept.call_args_list), "no backoff sleep after a slot wait"
        assert time.monotonic() - t0 < 0.1 * greenlight.SLOT_BUSY_TRIES + 1 and greenlight._backoff["spent"] == 0.0
        assert greenlight._slots["starved"]
        # once starved, the next call in this process tries once with a short wait: waits don't stack per project
        with mock.patch.object(greenlight.subprocess, "run", return_value=proc(0, out="ran")), \
                mock.patch.object(greenlight, "forge_slot", wraps=greenlight.forge_slot) as slots2, \
                mock.patch.object(greenlight, "_try_slot", return_value=None), contextlib.suppress(RuntimeError):
            greenlight.run(["glab", "api", "projects"], timeout=45)
        assert slots2.call_count == 1 and slots2.call_args.kwargs["wait"] == 5.0, slots2.call_args
        # ... and the first call that gets a slot again clears it: a long-lived dash.py isn't stuck failing fast
        os.close(held.pop())
        with mock.patch.object(greenlight.subprocess, "run", return_value=proc(0, out="ok")):
            assert greenlight.run(["glab", "api", "projects"], timeout=45) == "ok"
        assert not greenlight._slots["starved"]
    finally:
        for fd in held:
            os.close(fd)
greenlight._backoff["spent"] = 0.0
print("forge concurrency ok")

# ---- http_status, "no such host" classification, doctor() cmd tracing, and scan_ws op
assert greenlight.diag.classify("dial tcp: lookup gitlab.com: no such host") == "network"
assert greenlight._http_status("glab: HTTP 429 Too Many Requests") == 429
assert greenlight._http_status("503 Service Unavailable") == 503
assert greenlight._http_status("plain error") is None

diag_file = greenlight.diag.path()
diag_file.unlink(missing_ok=True)
with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="HTTP 503 Service Unavailable")), \
        mock.patch.object(greenlight.time, "sleep"), contextlib.suppress(RuntimeError):
    greenlight.run(["glab", "api", "projects"], tries=1)
with mock.patch.object(greenlight.diag.subprocess, "run", return_value=proc(0, out="Logged in")), \
        mock.patch.object(greenlight.diag.bins, "find", side_effect=lambda t, **kw: f"/usr/bin/{t}" if t == "glab" else None):
    doc = greenlight.diag.doctor()
assert any(c["check"] == "glab_auth" and c["ok"] is True for c in doc["checks"])
with mock.patch.object(greenlight, "scan", return_value={"rows": []}):
    greenlight.scan_cli("scan", workspace="ws-a")
evs = [json.loads(line) for line in diag_file.read_text().splitlines() if line.strip()]
assert any(e.get("kind") == "cmd" and e.get("tool") == "glab" and e.get("http_status") == 503 for e in evs), evs
assert any(e.get("kind") == "cmd" and e.get("tool") == "glab" and e.get("sub") == "auth" and e.get("ok") is True for e in evs), evs
assert any(e.get("kind") == "scan" and e.get("op") == "scan_ws" and e.get("one") is True for e in evs), evs
print("diag tracing ok")

# ---- MrCache: richer fingerprint, --fresh bypass, --workspace fresh fetch + non-clobbering locked merge
reset_state()
base_listed = {"updated_at": "t1", "sha": "s1", "detailed_merge_status": "mergeable", "has_conflicts": False,
               "draft": False, "blocking_discussions_resolved": True, "target_branch": "main", "title": "T",
               "milestone": {"title": "R1"}, "labels": ["a"], "assignees": [{"username": "u1"}], "reviewers": []}
fp0 = greenlight.mr_fingerprint(base_listed)
for field, val in [("blocking_discussions_resolved", False), ("target_branch", "release"), ("title", "T2"),
                   ("milestone", {"title": "R2"}), ("labels", ["a", "b"]), ("assignees", []),
                   ("reviewers", [{"username": "r1"}])]:
    assert greenlight.mr_fingerprint(base_listed | {field: val}) != fp0, f"fingerprint missed {field}"

with fake_forge():
    greenlight.scan(save=True)
    details_calls.clear()
    # --fresh (reuse=False) bypasses MrCache and refetches every MR
    greenlight.scan(save=False, reuse=False)
    assert sorted(details_calls) == [("acme/gadgets", 3), ("acme/widgets", 1), ("acme/widgets", 2)]
    # --workspace always fetches that workspace's MR fresh even when updated_at didn't move, and preserves other cache entries
    details_calls.clear()
    one_cache = greenlight.MrCache(full_scan=False, force_refresh=True)
    # Simulate another process updating mr_cache.json with an extra MR before one_cache.save(prune=False)
    disk_data = json.loads((STATE / "mr_cache.json").read_text())
    disk_data["mrs"]["gitlab:other/repo#99"] = {"fp": ["gitlab", "t"], "at": time.time(), "mr": {"iid": 99}}
    (STATE / "mr_cache.json").write_text(json.dumps(disk_data))
    one_cache.put("gitlab", "acme/widgets", 1, ["gitlab", "t2"], FORGE["acme/widgets"][1])
    one_cache.save(prune=False)
    after_disk = json.loads((STATE / "mr_cache.json").read_text())
    assert "gitlab:other/repo#99" in after_disk["mrs"] and "gitlab:acme/widgets#1" in after_disk["mrs"]
    details_calls.clear()
    greenlight.scan(workspace="ws-a", save=False)
    assert details_calls == [("acme/widgets", 1)], "scan --workspace refetches fresh even when updated_at is unchanged"
print("mr cache hardening ok")

# ---- keep_rows stale-patch rejection & _replay_row_patches preserving newly created workspace + dashboard_merges interaction
reset_state()
with fake_forge():
    full = greenlight.scan(save=True)
    saved = json.loads((STATE / "last.json").read_text())
    # A slow --workspace scan that started BEFORE last.json's full scan must NOT overwrite newer facts
    older_row = rows_by_name(saved)["ws-b"] | {"mr": rows_by_name(saved)["ws-b"]["mr"] | {"sha": "stale-old"}}
    assert greenlight.keep_rows([older_row], saved["scan_started_ns"] - 10, saved["scan_clock_id"])
    assert rows_by_name(json.loads((STATE / "last.json").read_text()))["ws-b"]["mr"]["sha"] == "sha2b"
    # A brand-new workspace created and scanned with --workspace AFTER a full scan started survives keep(full)
    brand_new = rows_by_name(saved)["ws-a"] | {"id": "id-ws-new", "name": "ws-new", "path": "/tmp/ws-new"}
    patch_ns = saved["scan_started_ns"] + 50
    assert greenlight.keep_rows([brand_new], patch_ns, saved["scan_clock_id"])
    older_full = {**full, "scan_started_ns": patch_ns - 5, "scan_clock_id": saved["scan_clock_id"]}
    # Make last.json's own scan_started_ns older than older_full so keep() accepts older_full and replays patches
    cur = json.loads((STATE / "last.json").read_text())
    cur["scan_started_ns"] = older_full["scan_started_ns"] - 5
    (STATE / "last.json").write_text(json.dumps(cur))
    assert greenlight.keep(older_full)
    kept = json.loads((STATE / "last.json").read_text())
    assert "ws-new" in rows_by_name(kept), "brand-new --workspace row must survive an older full scan"
    # Replay uses accepted_scan_started_ns when dashboard_merges bumped scan_started_ns
    replayed = greenlight._replay_row_patches(
        {"scan_started_ns": patch_ns + 1000, "accepted_scan_started_ns": patch_ns - 5,
         "scan_clock_id": saved["scan_clock_id"], "rows": full["rows"]},
        kept,
    )
    assert "ws-new" in rows_by_name(replayed)
print("row patches hardening ok")

# ---- per-row retryable forge failure preserves previous row (not blanked); non-retryable still errors
reset_state()
with fake_forge():
    good = greenlight.scan(save=True)
    prev_b = rows_by_name(good)["ws-b"]
    FORGE["acme/widgets"][2]["updated_at"] = "2026-11-30T05:00:00Z"  # force cache miss on ws-b

    def flaky_details(project, iid, forge="gitlab"):
        if (project, iid) == ("acme/widgets", 2):
            raise greenlight._cmd_error("glab api ...: HTTP 429 Too Many Requests", tool="glab", msg_class="rate_limit", rc=1, err="429")
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=flaky_details):
        res = greenlight.scan(save=True)
    by = rows_by_name(res)
    assert by["ws-b"]["_stale_forge"] is True and by["ws-b"]["_stale_class"] == "rate_limit"
    assert by["ws-b"]["mr"] == prev_b["mr"] and "cmd" not in by["ws-b"]["next"]
    assert not by["ws-a"].get("_stale_forge")

    def not_found_details(project, iid, forge="gitlab"):
        if (project, iid) == ("acme/widgets", 2):
            raise greenlight._cmd_error("glab api ...: 404 Not Found", tool="glab", msg_class="not_found", rc=1, err="404")
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=not_found_details):
        res2 = greenlight.scan(save=False)
    assert rows_by_name(res2)["ws-b"]["next"]["action"] == "greenlight couldn't evaluate (not_found): 404"  # stderr, not argv
    assert rows_by_name(res2)["ws-b"]["mr"] is None and rows_by_name(res2)["ws-b"]["next"]["step"] == "error"
    assert not rows_by_name(res2)["ws-b"].get("_stale_forge")
    # ... and the same 30-minute bound: one MR whose details keep timing out stops showing its old facts
    with mock.patch.object(greenlight, "mr_details", side_effect=flaky_details), \
            mock.patch.object(greenlight, "_previous_scan", return_value=({}, {r["id"]: r | {"_stale_since": int(time.time()) - 3600,
                                                                                                "_stale_seen": int(time.time()) - 60}
                                                                             for r in res["rows"]})):
        res3 = greenlight.scan(save=False)
    b3 = rows_by_name(res3)["ws-b"]
    assert b3["mr"] is None and b3["next"]["owner"] == "me" and b3["_stale_class"] == "rate_limit" and b3["_stale_lasting"], b3
    assert b3["_stale_since"] < time.time() - 3000  # the failure's start, kept
    # an auth failure on one MR's details (a token renewed mid-scan) rides the stale clock: carried, not asked at once
    def auth_details(project, iid, forge="gitlab"):
        if (project, iid) == ("acme/widgets", 2):
            raise greenlight._cmd_error("glab api ...: 401 Unauthorized", tool="glab", msg_class="auth", rc=1, err="401")
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=auth_details):
        b4 = rows_by_name(greenlight.scan(save=False))["ws-b"]
    assert b4["_stale_forge"] and b4["_stale_class"] == "auth" and not b4.get("_stale_lasting"), b4

    def odd_details(project, iid, forge="gitlab"):  # a reply nothing recognises (a proxy's error page)
        if (project, iid) == ("acme/widgets", 2):
            raise greenlight._cmd_error("glab api ...: <html>bad</html>", tool="glab", msg_class="other", rc=1, err="<html>")
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=odd_details):
        b5 = rows_by_name(greenlight.scan(save=False))["ws-b"]
    assert b5["_stale_forge"] and b5["_stale_class"] == "other" and not b5.get("_stale_lasting"), b5

    def full_disk_details(project, iid, forge="gitlab"):  # this machine's trouble: the row's facts didn't change
        if (project, iid) == ("acme/widgets", 2):
            with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="write cache: no space left on device")):
                return greenlight.run(["glab", "api", "x"], tries=1)
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=full_disk_details):
        b6 = rows_by_name(greenlight.scan(save=False))["ws-b"]
    assert b6["_stale_forge"] and b6["_stale_class"] == "disk_full" and not b6.get("_stale_lasting") and b6["mr"], b6

    def mux_details(project, iid, forge="gitlab"):
        if (project, iid) == ("acme/widgets", 2):
            with mock.patch.object(greenlight.subprocess, "run", return_value=proc(1, err="mux_client_request_session: write packet: Broken pipe")):
                return greenlight.run(["glab", "api", "x"], tries=1)
        return fake_details(project, iid, forge)

    with mock.patch.object(greenlight, "mr_details", side_effect=mux_details):
        b7 = rows_by_name(greenlight.scan(save=False))["ws-b"]
    assert b7["_stale_forge"] and b7["_stale_class"] == "ssh_mux" and not b7.get("_stale_lasting") and b7["mr"], b7
assert "disk_full" not in greenlight.FORGE_OUTAGE_CLASSES, "a full disk here is never a forge that is down"
print("per-row stale fallback ok")

# ---- whole-forge outage pings (@gitlab-down): pings once on auth/outage even if GitHub is up, auto-resolves, re-pings within 24h
reset_state()
pairs_mixed = {("gitlab", "acme/widgets"), ("gitlab", "acme/gadgets"), ("github", "acme/web")}
with mock.patch.object(greenlight, "gl_all", side_effect=greenlight._cmd_error("glab: invalid_grant", tool="glab", msg_class="auth", rc=1, err="invalid_grant")), \
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]), \
        mock.patch.object(greenlight, "release_milestone", return_value=None):
    _, _, _, _, failed = greenlight.list_projects(pairs_mixed, notify=True)
assert ("gitlab", "acme/widgets") in failed and ("gitlab", "acme/gadgets") in failed
assert "@gitlab-down" in greenlight.pinged()
outbox_1 = [e for e in greenlight.outbox_events() if e.get("key") == "@gitlab-down" and "text" in e]
assert len(outbox_1) == 1 and "glab auth login" in outbox_1[0]["text"], outbox_1
# Second failing scan during the same outage does NOT duplicate the ping
with mock.patch.object(greenlight, "gl_all", side_effect=greenlight._cmd_error("glab: invalid_grant", tool="glab", msg_class="auth", rc=1, err="invalid_grant")), \
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]), \
        mock.patch.object(greenlight, "release_milestone", return_value=None):
    greenlight.list_projects(pairs_mixed, notify=True)
assert len([e for e in greenlight.outbox_events() if e.get("key") == "@gitlab-down" and "text" in e]) == 1
# Recovery resolves @gitlab-down
with mock.patch.object(greenlight, "gl_all", return_value=[]), \
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]), \
        mock.patch.object(greenlight, "release_milestone", return_value=None):
    greenlight.list_projects(pairs_mixed, notify=True)
assert "@gitlab-down" not in greenlight.pinged()
assert any(e.get("resolve") == "@gitlab-down" for e in greenlight.outbox_events())
# A second outage within 24h still pings (not muted by FLAP)
with mock.patch.object(greenlight, "gl_all", side_effect=greenlight._cmd_error("glab: 503", tool="glab", msg_class="transient", rc=1, err="503")), \
        mock.patch.object(greenlight, "gh_open_prs", return_value=[]), \
        mock.patch.object(greenlight, "release_milestone", return_value=None):
    greenlight.list_projects(pairs_mixed, notify=True)
assert "@gitlab-down" in greenlight.pinged()
assert len([e for e in greenlight.outbox_events() if e.get("key") == "@gitlab-down" and "text" in e]) == 2
print("outage pings ok")

# ---- dash.moves() belt-and-braces: suppresses merge and ready even if a stale row still carried cmd
stale_merge_row = {"project": "acme/widgets", "forge": "gitlab", "name": "w", "path": "/x", "goal": "Merge !1: x",
                   "mr": {"iid": 1, "state": "opened", "role": "author", "conflicts": False, "sha": "s", "ref": "!1",
                          "target_branch": "main", "source_branch": "b", "web_url": "u"},
                   "next": {"step": "merge", "owner": "greenlight", "action": "merge", "cmd": ["glab", "mr", "merge", "1"]}}
assert [m["kind"] for m in dash.moves(stale_merge_row)] == ["merge"]
assert dash.moves(stale_merge_row | {"_stale_forge": True}) == []
stale_ready_row = stale_merge_row | {"next": {"step": "ready", "owner": "me", "action": "mark ready", "cmd": ["glab", "mr", "update", "1", "--ready"]}}
assert [m["kind"] for m in dash.moves(stale_ready_row)] == ["ready"]
assert dash.moves(stale_ready_row | {"_stale_forge": True}) == []
print("dash stale moves ok")

print("test_incremental_scan ok")
