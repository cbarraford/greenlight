#!/usr/bin/env python3
"""Optional forge webhook listener: verified GitHub / GitLab events queue debounced micro-ticks (microtick.py).

    webhooks.py serve [--bind ADDR] [--port N]   listen (default 127.0.0.1:8787; put Tailscale Funnel or a
                                                 reverse proxy in front for the forge to reach it)
    webhooks.py check                            which forges have a secret configured (never prints one)

Off unless config.json says so:
  "microticks": {"webhooks": {"enabled": true, "bind": "127.0.0.1", "port": 8787}}
Secrets, never logged: env GREENLIGHT_WEBHOOK_GITHUB_SECRET / GREENLIGHT_WEBHOOK_GITLAB_SECRET, else the files
$GREENLIGHT_HOME/webhooks/github.secret / gitlab.secret. A forge with no secret is refused outright.

Each POST is checked before its JSON is parsed:
  GitHub  X-Hub-Signature-256: sha256=<hex HMAC-SHA256 of the raw body>   (hmac.compare_digest)
  GitLab  X-Gitlab-Token: <the secret>                                     (hmac.compare_digest)
  no forge header 400 · no length 411 · body over 256 KB 413 · no secret configured 403 · no signature 401 ·
  a bad one 403 · bad JSON 400 · an event or repo this install doesn't track 202 (ignored) · queued 202.
Mapped events: CI finishing (check_suite / check_run / workflow_run completed, status; GitLab pipeline success,
failed or canceled), PR/MR updates, reviews and comments. The repo and branch (or MR number) pick the local
worktree(s) from the last scan ($GREENLIGHT_HOME/last.json). The trail gets the forge, event kind, outcome and
hashed repo/workspace only: never a header, token, payload or name.
"""
from __future__ import annotations

import hashlib
import hmac
import http.server
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diag  # noqa: E402
import microtick  # noqa: E402

MAX_BODY = 256 * 1024
DEFAULT_BIND, DEFAULT_PORT = "127.0.0.1", 8787
SECRET_ENV = {"github": "GREENLIGHT_WEBHOOK_GITHUB_SECRET", "gitlab": "GREENLIGHT_WEBHOOK_GITLAB_SECRET"}
CI_DONE_GITHUB = {"check_suite", "check_run", "workflow_run"}
GITHUB_EVENTS = CI_DONE_GITHUB | {"status", "pull_request", "pull_request_review", "pull_request_review_comment",
                                  "pull_request_review_thread", "issue_comment"}
GITLAB_PIPELINE_DONE = {"success", "failed", "canceled"}
GITHUB_STATUS_DONE = {"success", "failure", "error"}


def settings() -> dict[str, Any]:
    raw = microtick.config().get("webhooks")
    return raw if isinstance(raw, dict) else {}


def secret(forge: str) -> bytes | None:
    """The forge's shared secret (env first, then the 0600 file), or None. Never logged."""
    if v := os.environ.get(SECRET_ENV[forge], "").strip():
        return v.encode()
    f = microtick.home() / "webhooks" / f"{forge}.secret"
    if f.is_symlink():
        return None
    try:
        with open(f, encoding="utf-8") as fh:
            v = fh.read().strip()
    except OSError:
        return None
    return v.encode() if v else None


def verify(forge: str, headers: Any, body: bytes, key: bytes | None) -> int:
    """0 when the request is authentic, else the HTTP status to refuse it with (401 unsigned, 403 bad/unconfigured)."""
    if not key:
        return 403
    if forge == "github":
        sig = headers.get("X-Hub-Signature-256") or ""
        if not sig:
            return 401
        want = "sha256=" + hmac.new(key, body, hashlib.sha256).hexdigest()
        return 0 if hmac.compare_digest(sig.strip().lower().encode(), want.encode()) else 403
    tok = headers.get("X-Gitlab-Token") or ""
    if not tok:
        return 401
    return 0 if hmac.compare_digest(tok.encode(), key) else 403


def forge_of(headers: Any) -> tuple[str | None, str]:
    """('github'|'gitlab'|None, the event name)."""
    if ev := headers.get("X-GitHub-Event"):
        return "github", ev.strip().lower()
    if ev := headers.get("X-Gitlab-Event"):
        return "gitlab", ev.strip().lower()
    return None, ""


def _get(d: Any, *path: str) -> Any:
    for p in path:
        d = d.get(p) if isinstance(d, dict) else None
    return d


def _ints(values: Any) -> set[int]:
    return {n for n in values if isinstance(n, int) and not isinstance(n, bool)}


def github_target(event: str, p: dict[str, Any]) -> tuple[str, str | None, set[str], set[int]] | None:
    """(reason, repo, branches, PR numbers) for a GitHub event worth a micro-tick, else None."""
    if event not in GITHUB_EVENTS:
        return None
    repo = _get(p, "repository", "full_name")
    branches: set[str] = set()
    numbers: set[Any] = set()
    if event in CI_DONE_GITHUB:
        obj = p.get(event)
        if p.get("action") != "completed" or not isinstance(obj, dict):
            return None
        branches.add(_get(obj, "head_branch") or _get(obj, "check_suite", "head_branch") or "")
        prs = (obj.get("pull_requests") or []) + (_get(obj, "check_suite", "pull_requests") or [])
        numbers |= {pr.get("number") for pr in prs if isinstance(pr, dict)}
        reason = "ci"
    elif event == "status":
        if p.get("state") not in GITHUB_STATUS_DONE:
            return None
        branches |= {b.get("name") or "" for b in p.get("branches") or [] if isinstance(b, dict)}
        reason = "ci"
    elif event == "issue_comment":
        if not _get(p, "issue", "pull_request"):
            return None  # a plain issue's comment: no PR, no workspace
        numbers.add(_get(p, "issue", "number"))
        reason = "comment"
    else:
        branches.add(_get(p, "pull_request", "head", "ref") or "")
        numbers.add(_get(p, "pull_request", "number"))
        reason = "mr" if event == "pull_request" else "review"
    return reason, repo, {b for b in branches if isinstance(b, str) and b}, _ints(numbers)


def gitlab_target(event: str, p: dict[str, Any]) -> tuple[str, str | None, set[str], set[int]] | None:
    """(reason, project, branches, MR iids) for a GitLab event worth a micro-tick, else None."""
    kind = p.get("object_kind")
    repo = _get(p, "project", "path_with_namespace")
    attrs = p.get("object_attributes")
    if not isinstance(attrs, dict):
        return None
    if kind == "pipeline":
        if attrs.get("status") not in GITLAB_PIPELINE_DONE:
            return None
        branches = {b for b in (attrs.get("ref"), _get(p, "merge_request", "source_branch")) if isinstance(b, str) and b}
        return "ci", repo, branches, _ints({_get(p, "merge_request", "iid")})
    if kind == "merge_request":
        reason = "review" if attrs.get("action") in ("approved", "unapproved") else "mr"
        branches = {b for b in (attrs.get("source_branch"),) if isinstance(b, str) and b}
        return reason, repo, branches, _ints({attrs.get("iid")})
    if kind == "note" and attrs.get("noteable_type") == "MergeRequest":
        branches = {b for b in (_get(p, "merge_request", "source_branch"),) if isinstance(b, str) and b}
        return "comment", repo, branches, _ints({_get(p, "merge_request", "iid")})
    return None


def scanned_rows() -> list[dict[str, Any]]:
    try:
        with open(microtick.home() / "last.json", encoding="utf-8") as fh:
            rows = json.load(fh).get("rows") or []
        return [r for r in rows if isinstance(r, dict)]
    except (OSError, ValueError, AttributeError):
        return []


def match(forge: str, repo: str | None, branches: set[str], numbers: set[int], rows: list[dict[str, Any]]) -> list[str]:
    """Paths of the scanned workspaces this event is about: same forge and repo, and its branch or MR number."""
    if not repo:
        return []
    out = []
    for r in rows:
        if r.get("forge") != forge or str(r.get("project") or "").lower() != repo.lower() or not r.get("path"):
            continue
        iid = (r.get("mr") or {}).get("iid") if isinstance(r.get("mr"), dict) else None
        if r.get("branch") in branches or (iid is not None and iid in numbers) or r.get("linked_mr") in numbers:
            out.append(r["path"])
    return sorted(set(out))


def handle(headers: Any, body: bytes, rows: list[dict[str, Any]] | None = None) -> tuple[int, str]:
    """One verified-or-refused delivery: (HTTP status, a one-word outcome). The pure core of the HTTP handler."""
    forge, event = forge_of(headers)
    if not forge:
        return 400, "no_forge"
    if (code := verify(forge, headers, body, secret(forge))):
        return code, "unsigned" if code == 401 else "bad_signature"
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return 400, "bad_json"
    if not isinstance(payload, dict):
        return 400, "bad_json"
    target = (github_target if forge == "github" else gitlab_target)(event, payload)
    if not target:
        return 202, "ignored_event"
    reason, repo, branches, numbers = target
    paths = match(forge, repo, branches, numbers, scanned_rows() if rows is None else rows)
    if not paths:
        diag.event("webhook", forge=forge, reason=reason, outcome="unknown_repo", repo_h=diag.h(repo))
        return 202, "unknown_repo"
    for p in paths:
        microtick.enqueue(p, reason)
    diag.event("webhook", forge=forge, reason=reason, outcome="queued", repo_h=diag.h(repo), n=len(paths))
    return 202, "queued"


class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "greenlight-webhooks"
    sys_version = ""
    timeout = 10

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - the stdlib's name
        pass  # the request line holds a path and a peer address: the trail gets the outcome alone

    def _reply(self, code: int, outcome: str) -> None:
        body = json.dumps({"status": outcome}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - the stdlib's name
        self._reply(405, "method")

    def do_POST(self) -> None:  # noqa: N802 - the stdlib's name
        with diag.span("webhook_req") as d:
            raw_len = (self.headers.get("Content-Length") or "").strip()
            if not raw_len or not (raw_len.isascii() and raw_len.isdigit()):
                code, outcome = 411, "no_length"
            elif (n := int(raw_len)) > MAX_BODY:
                code, outcome = 413, "too_large"
                self.close_connection = True  # never read the oversized body
            else:
                try:
                    body = self.rfile.read(n)
                except TimeoutError:
                    code, outcome, self.close_connection = 408, "timeout", True
                except OSError:
                    code, outcome, self.close_connection = 400, "incomplete", True
                else:
                    if len(body) != n:
                        code, outcome, self.close_connection = 400, "incomplete", True
                    else:
                        code, outcome = handle(self.headers, body)
            d.update(rc=code, outcome=outcome)
            self._reply(code, outcome)


def server(bind: str = DEFAULT_BIND, port: int = DEFAULT_PORT) -> http.server.ThreadingHTTPServer:
    srv = http.server.ThreadingHTTPServer((bind, port), Handler)
    srv.daemon_threads = True
    return srv


def _arg(argv: list[str], name: str, default: str) -> str:
    for i, a in enumerate(argv):
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return default


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "help"
    cfg = settings()
    if cmd == "check":
        print(json.dumps({"enabled": cfg.get("enabled") is True,
                          **{f: secret(f) is not None for f in SECRET_ENV}}, indent=1))
        return 0
    if cmd == "serve":
        if cfg.get("enabled") is not True:
            print('webhooks are off: set config.json "microticks": {"webhooks": {"enabled": true}}', file=sys.stderr)
            return 2
        bind = _arg(argv, "--bind", str(cfg.get("bind") or DEFAULT_BIND))
        port = int(_arg(argv, "--port", str(cfg.get("port") or DEFAULT_PORT)))
        srv = server(bind, port)
        diag.event("webhook", outcome="listening", **{f: secret(f) is not None for f in SECRET_ENV})
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    diag.install("webhooks")
    sys.exit(main(sys.argv[1:]))
