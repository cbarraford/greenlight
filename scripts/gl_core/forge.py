"""GitLab & GitHub forge API normalization, MR detail caching, and approval rules.

Stdlib-only: runtime hooks (`run`, `CONFIG`, `STATE`, `PROJECT_HOST`,
`repo_main`, `ade_common`, `_me`, `lifecycle_doc`, `lifecycle_opts`, etc.) are
injected via `gl` so `scripts/greenlight.py` monkeypatches intercept all calls.
"""
from __future__ import annotations

import contextlib
import contextvars
import copy
import datetime
import fcntl
import ipaddress
import json
import os
import re
import threading
import time
import urllib.parse
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from .lifecycle import gh_rules_policy, opt_val

MR_CACHE = "mr_cache.json"
GITHUB_CACHE_TTL = 120
MERGED_CACHE_TTL = 86400  # a merged PR can't be reopened: once a day is enough
RENEW_TTL = 6 * 3600  # an open PR gh_renew() keeps current is still read in full this often
LIVE_PIPELINE: frozenset[str] = frozenset({"created", "waiting_for_resource", "preparing", "pending", "running", "scheduled"})
TERMINAL_PIPELINE: frozenset[str] = frozenset({"success", "failed", "canceled", "cancelled", "skipped", "manual"})
LIVE_MERGE_STATUS: frozenset[str] = frozenset({"checking", "unchecked", "ci_still_running", "approvals_syncing", "preparing", "in_merge_queue"})

GH_THREADS = """pageInfo { hasNextPage endCursor } nodes { id isResolved
        first: comments(first: 1) { nodes { author { login } body path line } } last: comments(last: 1) { totalCount nodes { author { login } } } }"""
GH_THREADS_QUERY = """query($owner: String!, $name: String!, $n: Int!, $after: String!) { repository(owner: $owner, name: $name) {
  pullRequest(number: $n) { reviewThreads(first: 100, after: $after) { """ + GH_THREADS + """ } } } }"""
# What moves on an open PR without its updatedAt moving: checks, mergeability, the base branch, review state. gh_pr() reads it with
# the rest of one PR; gh_live() reads only this, for many PRs at once.
GH_REPO_FIELDS = "defaultBranchRef { name } viewerDefaultMergeMethod mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed"
GH_LIVE_FIELDS = """state isDraft url updatedAt headRefOid baseRefName mergeable mergeStateStatus isInMergeQueue reviewDecision
      baseRef { target { oid } branchProtectionRule { requiredApprovingReviewCount requiresLinearHistory } }
      reviewRequests(first: 20) { nodes { requestedReviewer { ... on User { login } ... on Team { name } } } }
      latestOpinionatedReviews(first: 30) { nodes { state author { login } } }
      commits(last: 1) { nodes { commit { statusCheckRollup { state contexts(first: 100) { pageInfo { hasNextPage } nodes { __typename
        ... on CheckRun { name status conclusion detailsUrl checkSuite { workflowRun { workflow { name } } } }
        ... on StatusContext { context state targetUrl } } } } } } }"""
GH_LIVE_BATCH = 20  # five lists each: 20 PRs are one point
GL_LIVE_BATCH = 20  # batched GitLab GraphQL live-status query size
GL_LIVE_FIELDS = (
    "iid state updatedAt draft conflicts detailedMergeStatus diffHeadSha "
    "userNotesCount resolvableDiscussionsCount resolvedDiscussionsCount "
    "headPipeline { id status path } approvalsRequired approvalsLeft "
    "approvedBy { pageInfo { hasNextPage } nodes { username } }"
)
# Explicit GitLab GraphQL DetailedMergeStatus enum -> REST detailed_merge_status mapping.
# Unknown values fail closed to a full REST read so renewal never invents or loses blocker state.
GL_DETAILED_MERGE_STATUS: dict[str, str] = {
    "APPROVALS_SYNCING": "approvals_syncing",
    "BLOCKED_STATUS": "merge_request_blocked",
    "BROKEN_STATUS": "broken_status",
    "CHECKING": "checking",
    "CI_MUST_PASS": "ci_must_pass",
    "CI_STILL_RUNNING": "ci_still_running",
    "COMMITS_STATUS": "commits_status",
    "CONFLICT": "conflict",
    "DISCUSSIONS_NOT_RESOLVED": "discussions_not_resolved",
    "DRAFT_STATUS": "draft_status",
    "EXTERNAL_STATUS_CHECKS": "status_checks_must_pass",
    "JIRA_ASSOCIATION": "jira_association_missing",
    "MERGEABLE": "mergeable",
    "NEED_REBASE": "need_rebase",
    "NOT_APPROVED": "not_approved",
    "NOT_OPEN": "not_open",
    "PREPARING": "preparing",
    "REQUESTED_CHANGES": "requested_changes",
    "SECURITY_POLICY_VIOLATIONS": "security_policy_violations",
    "TITLE_REGEX": "title_regex",
    "UNCHECKED": "unchecked",
}
# GitHub charges a point per 100 lists a query could open, rounded up. Each thread opens two, so 40 threads keep this at one
# point (100 made it two), and gh_pr() pages on when a PR has more.
GH_OPEN_PRS = 60  # ... and with this many open PRs listed beside it, still one
GH_LIST_SCALARS = ("number", "headRefName", "baseRefName", "updatedAt", "headRefOid", "isDraft", "reviewDecision", "isCrossRepository")  # valid in both GraphQL and `gh pr list --json`
GH_OPEN_PRS_FIELDS = (
    f"openPrs: pullRequests(states: OPEN, first: {GH_OPEN_PRS}, orderBy: {{field: CREATED_AT, direction: DESC}}) "
    f"{{ pageInfo {{ hasNextPage }} nodes {{ {' '.join(GH_LIST_SCALARS)} author {{ login }} "
    "headRepository { name nameWithOwner } headRepositoryOwner { login } "
    "closingIssuesReferences(first: 100) { nodes { number } } } }"
)
GH_PR_FIELDS = """number title body createdAt mergedAt closedAt author { login avatarUrl } headRefName isCrossRepository
      headRepository { name nameWithOwner } headRepositoryOwner { login }
      labels(first: 30) { nodes { name } }
      milestone { title }
      assignees(first: 20) { nodes { login avatarUrl } }
      myReviews: reviews(last: 30) { totalCount nodes { author { login } commit { oid } } }
      reviewThreads(first: 40) { """ + GH_THREADS + """ }"""


def _gh_pr_query(extra_repo_fields: str = "") -> str:
    extra = f"\n    {extra_repo_fields}" if extra_repo_fields else ""
    return f"""query($owner: String!, $name: String!, $n: Int!) {{
  viewer {{ login }}
  repository(owner: $owner, name: $name) {{
    {GH_REPO_FIELDS}{extra}
    pullRequest(number: $n) {{
      {GH_LIVE_FIELDS}
      {GH_PR_FIELDS}
    }}
  }}
}}"""


GH_PR_QUERY = _gh_pr_query()
GH_OPEN_PRS_WITH_QUERY = _gh_pr_query(GH_OPEN_PRS_FIELDS)
GH_STATE: dict[str, str] = {"OPEN": "opened", "MERGED": "merged", "CLOSED": "closed"}
GH_ROLLUP: dict[str, str] = {"SUCCESS": "success", "PENDING": "running", "EXPECTED": "running", "FAILURE": "failed", "ERROR": "failed"}

APPROVAL_RULES_TTL = 3600
APPROVAL_RULES_MISS_TTL = 300
_APPROVAL_RULES_LOCK = threading.Lock()
_APPROVAL_RULES_SEQ: dict[str, int] = {}


class _InFlight[T]:
    """Single-flight coordination cell shared by concurrent callers for the same key."""

    __slots__ = ("done", "value", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: T
        self.error: BaseException | None = None


class FreshPolicyScope:
    """Per-operation tracker ensuring each `(project, branch)` policy is fetched live at most once per fresh scope."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._results: dict[tuple[str, str], dict[str, Any] | None] = {}

    def lookup(self, project: str, branch: str) -> tuple[bool, dict[str, Any] | None]:
        with self._lock:
            if (project, branch) in self._results:
                val = self._results[(project, branch)]
                return True, (copy.deepcopy(val) if isinstance(val, dict) else None)
            return False, None

    def record(self, project: str, branch: str, val: dict[str, Any] | None) -> None:
        with self._lock:
            self._results[(project, branch)] = copy.deepcopy(val) if isinstance(val, dict) else None


_FRESH_POLICY_SCOPE: contextvars.ContextVar[FreshPolicyScope | None] = contextvars.ContextVar(
    "gh_fresh_policy_scope", default=None,
)


@contextlib.contextmanager
def fresh_branch_policy(scope: FreshPolicyScope | None = None) -> Iterator[FreshPolicyScope]:
    """Revalidate GitHub branch rulesets live once per `(project, branch)` within this context."""
    active = FreshPolicyScope() if scope is None else scope
    tok = _FRESH_POLICY_SCOPE.set(active)
    try:
        yield active
    finally:
        _FRESH_POLICY_SCOPE.reset(tok)


_APPROVAL_RULES_INFLIGHT_LOCK = threading.Lock()
_APPROVAL_RULES_INFLIGHT: dict[tuple[Any, ...], _InFlight[dict[str, Any] | None]] = {}
_BRANCH_RULES_INFLIGHT_LOCK = threading.Lock()
_BRANCH_RULES_INFLIGHT: dict[tuple[Any, ...], _InFlight[list[Any] | None]] = {}
GITLAB_CLONES: dict[str, set[str]] = {}  # adopt.repo_map()'s GitLab projects -> their servers ("" is gitlab.com)


def forge_host(project: Any, *, gl: Any) -> str:
    """Custom hostname for a self-hosted project, or empty string for github.com / gitlab.com."""
    key = str(project or "").strip()
    if not key:
        return ""
    if key in gl.PROJECT_HOST:
        return str(gl.PROJECT_HOST[key])
    if not gl.CONFIG.get("forges"):
        return ""
    main_path = gl.repo_main(key)
    if main_path:
        url = gl.ade_common._primary_remote_url(main_path)
        host, _ = gl.ade_common.parse_remote_url(url)
        h = gl.ade_common.SSH_HOST_ALIASES.get((host or "").strip().lower(), (host or "").strip().lower())
        if h and h not in ("github.com", "gitlab.com") and gl.forge_for_host(h):
            gl.PROJECT_HOST[key] = h
            return str(h)
    gl.PROJECT_HOST[key] = ""
    return ""


def gitlab_host(project: Any, *, gl: Any) -> str:
    """forge_host() for a GitLab project, never a GitHub server. A name no GitLab clone has takes the server of the one
    that differs only in letter case (GitLab ignores it); clones on several servers don't tell."""
    key = str(project or "").strip()
    h = gl.forge_host(project)
    if h and gl.forge_for_host(h) != "github":
        return str(h)
    clones = GITLAB_CLONES
    hosts = clones.get(key) or {s for p, servers in clones.items() if p.lower() == key.lower() for s in servers}
    host = next(iter(hosts)) if len(hosts) == 1 else ""
    return host if gl.forge_for_host(host) == "gitlab" else ""


def _host_for(tool: str, project: str, *, gl: Any) -> str:
    return gitlab_host(project, gl=gl) if tool == "glab" else gl.forge_host(project)


def forge_repo(project: str, *, gl: Any) -> str:
    """Host-qualified repo spec for `gh`/`glab -R` when self-hosted, else bare `owner/repo`."""
    h = gl.forge_host(project)
    return f"{h}/{project}" if h else project


# Variables that send `gh` or `glab` to another server than its own
_SERVER_VARS = {"gh": ("github.com", ("GH_HOST",)), "glab": ("gitlab.com", ("GITLAB_HOST", "GITLAB_URI", "GL_HOST"))}
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$")
_TEXT_VALUE_FLAGS: frozenset[str] = frozenset({
    "-b", "--body", "-t", "--title", "-d", "--description", "-m", "--message",
    "-n", "--notes", "--note", "--comment", "-c", "-f", "-F", "--field",
    "--raw-field", "-H", "--header", "-q", "--jq", "--template", "--search",
    "--input", "--assignee", "--label", "--milestone", "--reviewer",
    "--head", "--base", "-s", "--source-branch", "--target-branch",
})


def _valid_port(port_s: str) -> bool:
    return 1 <= len(port_s) <= 5 and port_s.isascii() and port_s.isdigit() and 1 <= int(port_s) <= 65535


def clean_host(raw: Any) -> str:
    """Normalize a forge hostname (`strip`, lowercase, drop scheme/slash); '' if empty or invalid."""
    if not isinstance(raw, str):
        return ""
    h = re.sub(r"^https?://", "", raw.strip().lower()).rstrip("/")
    if not h or "/" in h or "@" in h:
        return ""
    if h.startswith("["):
        end = h.find("]")
        if end <= 1:
            return ""
        addr, rest = h[1:end], h[end + 1 :]
        if "%" in addr:
            return ""
        try:
            ipaddress.IPv6Address(addr)
        except ValueError:
            return ""
        if not rest:
            return h
        return h if rest.startswith(":") and _valid_port(rest[1:]) else ""
    name = h
    if ":" in h:
        name, _, port_s = h.partition(":")
        if not name or not _valid_port(port_s):
            return ""
    return h if all(_HOST_LABEL_RE.fullmatch(lbl) for lbl in name.split(".")) else ""


def _flag_value(args: Sequence[str], *names: str) -> str:
    i = 0
    while i < len(args):
        a = str(args[i])
        if a == "--":
            break
        if a in names and i + 1 < len(args):
            return str(args[i + 1])
        for n in names:
            if a.startswith(f"{n}="):
                return a.split("=", 1)[1]
        if a in _TEXT_VALUE_FLAGS:
            i += 2
            continue
        i += 1
    return ""


def _configured_hosts(config: dict[str, Any] | None, kind: str) -> set[str]:
    custom = config.get("forges") if isinstance(config, dict) else None
    if not isinstance(custom, dict):
        return set()
    return {h for k, v in custom.items() if v == kind and (h := clean_host(k))}


def _repo_host(repo: str, tool: str, config: dict[str, Any] | None) -> str | None:
    s = repo.strip()
    has_scheme = bool(re.match(r"^https?://", s, re.I))
    rest = (re.sub(r"^https?://", "", s, flags=re.I) if has_scheme else s).rstrip("/")
    if rest.count("/") < 2:
        return None
    first = clean_host(rest.split("/", 1)[0])
    if not first:
        return None
    if tool == "gh" or has_scheme:
        return first
    if first in ("gitlab.com", "localhost") or ":" in first or first.startswith("["):
        return first
    return first if first in _configured_hosts(config, "gitlab") else None


def cmd_host(
    cmd: Sequence[str],
    tool: str,
    *,
    config: dict[str, Any] | None = None,
    use_env: bool = False,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Target forge hostname for a `gh`/`glab` command, or None when using the CLI's default server."""
    if tool not in _SERVER_VARS:
        return None
    args = cmd[1:]
    sub = str(args[0]) if args else ""
    if sub in ("api", "auth"):
        if h := clean_host(_flag_value(args[1:], "--hostname")):
            return h
    elif repo := _flag_value(args, "-R", "--repo"):
        if rh := _repo_host(repo, tool, config):
            return rh
    if use_env:
        src = os.environ if env is None else env
        for var in _SERVER_VARS[tool][1]:
            if h := clean_host(src.get(var, "")):
                return h
    return None


def whoami_cmds(config: dict[str, Any]) -> list[tuple[list[str], str]]:
    """Ordered `(argv, json_key)` probes for `whoami()`: configured self-hosted forges first, then public defaults."""
    cmds: list[tuple[list[str], str]] = []
    seen: set[tuple[str, str]] = set()
    custom = config.get("forges") if isinstance(config, dict) else None
    if isinstance(custom, dict):
        for raw_host, kind in custom.items():
            if kind not in ("gitlab", "github"):
                continue
            h = clean_host(raw_host)
            if not h or h in ("gitlab.com", "github.com") or (kind, h) in seen:
                continue
            seen.add((kind, h))
            if kind == "gitlab":
                cmds.append((["glab", "api", "--hostname", h, "user"], "username"))
            else:
                cmds.append((["gh", "api", "--hostname", h, "user"], "login"))
    cmds.append((["glab", "api", "user"], "username"))
    cmds.append((["gh", "api", "user"], "login"))
    return cmds


def auth_login_cmd(tool: str, host: Any = None) -> str:
    """CLI sign-in command for `tool`, adding `--hostname` when needed."""
    h = clean_host(host)
    if tool == "glab":
        return f"glab auth login --hostname {h or 'gitlab.com'}"
    if tool == "gh":
        return f"gh auth login --hostname {h}" if h and h != "github.com" else "gh auth login"
    return ""


def auth_fix(tool: str, host: Any = None, *, hosts: Sequence[Any] = ()) -> str:
    """Human-facing sign-in fix for a forge CLI, naming the failing server(s) when self-hosted."""
    if tool not in _SERVER_VARS:
        return ""
    uniq = sorted({h for raw in hosts if (h := clean_host(raw))})
    if len(uniq) > 1:
        return f"run {tool} auth login --hostname <host> ({', '.join(uniq)}), then ↻"
    target = uniq[0] if len(uniq) == 1 else host
    return f"run {auth_login_cmd(tool, target)}, then ↻"


def sso_fix(host: Any = None) -> str:
    """Human-facing SSO fix for GitHub, naming `host` when self-hosted."""
    h = clean_host(host) or "github.com"
    return f"open {h}/orgs/<your organization>/sso, run {auth_login_cmd('gh', h)}, then ↻"


def _public_host(tool: str, project: str, *, gl: Any) -> str:
    """github.com or gitlab.com, for a command meant for it while a variable in the shell names another server; else empty."""
    public, names = _SERVER_VARS[tool]
    other = next((v for n in names if (v := os.environ.get(n))), public)
    if re.sub(r"^https?://", "", other.strip().lower()).rstrip("/") == public:
        return ""
    # With servers of your own in `forges`, only a project whose checkout is here is surely not on one of them
    return public if not gl.CONFIG.get("forges") or project and gl.repo_main(project) else ""


def gh_host_flags(project: str, *, gl: Any) -> list[str]:
    h = gl.forge_host(project) or _public_host("gh", project, gl=gl)
    return ["--hostname", h] if h else []


_API_PROJECT_RE = re.compile(r"(?:repos/([^/?]+/[^/?]+)|projects/([^/?]+))(?:[/?]|$)")


def with_host(cmd: list[str], *, gl: Any) -> list[str]:
    """A `gh`/`glab` command with the server added when it isn't the one the CLI would ask: a self-hosted project's,
    or the public one while GH_HOST or GITLAB_HOST is set."""
    tool = os.path.basename(cmd[0])
    if tool not in _SERVER_VARS:
        return cmd
    if cmd[1:2] == ["api"]:
        if "--hostname" in cmd:
            return cmd
        found = next((m for a in cmd[2:] if (m := _API_PROJECT_RE.match(a))), None)
        project = urllib.parse.unquote(found[1] or found[2]) if found else ""
        h = _host_for(tool, project, gl=gl) or _public_host(tool, project, gl=gl)
        return [*cmd[:2], "--hostname", h, *cmd[2:]] if h else cmd
    i = next((n + 1 for n, a in enumerate(cmd) if a in ("-R", "--repo")), len(cmd))
    if i >= len(cmd):
        return cmd
    h = _host_for(tool, cmd[i], gl=gl) or _public_host(tool, cmd[i], gl=gl)
    return [*cmd[:i], f"{h}/{cmd[i]}", *cmd[i + 1:]] if h else cmd


def host_for_gl_path(path: str, *, gl: Any) -> str:
    if path.startswith("projects/"):
        parts = path.split("/", 2)
        if len(parts) >= 2:
            return gitlab_host(urllib.parse.unquote(parts[1].split("?", 1)[0]), gl=gl)
    return ""


def gl_api(path: str, host: str = "", *, gl: Any) -> Any:
    h = host or host_for_gl_path(path, gl=gl)
    cmd = ["glab", "api"]
    if h and h != "gitlab.com":
        cmd += ["--hostname", h]
    cmd.append(path)
    return json.loads(gl.run(cmd, timeout=45, tries=3))


def gl_all(path: str, host: str = "", *, gl: Any) -> list[Any]:
    out: list[Any] = []
    page = 1
    while True:
        url = f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}"
        batch = gl.gl(url, host=host) if host else gl.gl(url)
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def pid(project: str) -> str:
    return urllib.parse.quote(project, safe="")


def forge_for_host(host: Any, *, config: dict[str, Any], aliases: dict[str, str]) -> str | None:
    """Map a git remote hostname to `'github' | 'gitlab' | None`."""
    h = aliases.get((host or "").strip().lower(), (host or "").strip().lower())
    if h == "github.com":
        return "github"
    if h == "gitlab.com":
        return "gitlab"
    custom = config.get("forges")
    if isinstance(custom, dict):
        for k, v in custom.items():
            if isinstance(k, str) and k.strip().lower() == h and v in ("github", "gitlab"):
                return str(v)
    return None


def decode_project(project_id: Any, *, gl: Any) -> tuple[str, str, str] | None:
    """Recognize a project without changing the host used for forge requests."""
    kind, _, rest = (project_id or "").partition(":")
    if kind == "github" and rest:
        return "github", rest, ""
    host, _, path = rest.partition("/")
    if kind == "git" and path and (forge := gl.forge_for_host(host)):
        h = gl.ade_common.SSH_HOST_ALIASES.get(host.strip().lower(), host.strip().lower())
        return str(forge), path, "" if h in ("github.com", "gitlab.com") else h
    return None


def forge_project(project_id: Any, *, gl: Any) -> tuple[str, str] | None:
    """Register the host for a scan or preflight and return the forge and project."""
    if decoded := decode_project(project_id, gl=gl):
        forge, path, host = decoded
        gl.PROJECT_HOST[path] = host
        return forge, path
    return None


def ref(forge: Any, n: Any) -> str:
    return f"#{n}" if forge == "github" else f"!{n}"


def release_milestone(project: str, forge: str = "gitlab", *, gl: Any) -> dict[str, Any] | None:
    """The active milestone named `<prefix>x.y.z` due latest, or None when ambiguous."""
    prefix = re.escape(opt_val(gl.lifecycle_opts(project), "milestone") or "Release-")
    if forge == "github":
        ms = [
            {**m, "due_date": (m.get("due_on") or "")[:10]}
            for m in gl.gh("api", *gh_host_flags(project, gl=gl), f"repos/{project}/milestones?state=open&per_page=100")
        ]
    else:
        ms = gl.gl_all(f"projects/{gl.pid(project)}/milestones?state=active")
    ms = [m for m in ms if re.fullmatch(prefix + r"\d+\.\d+\.\d+", m["title"]) and m.get("due_date")]
    ms.sort(key=lambda m: m["due_date"], reverse=True)
    if not ms or (len(ms) > 1 and ms[0]["due_date"] == ms[1]["due_date"]):
        return None
    return ms[0]


def gl_mr_subfetches(project: str, base: str, mr: dict[str, Any], *, gl: Any) -> tuple[dict[str, Any], bool, bool]:
    """Fetch independent GitLab MR details (discussions, approvals, jobs, blocks) in parallel."""
    pl = mr.get("head_pipeline") or {}
    need_failed = pl.get("status") == "failed" and bool(pl.get("id"))
    need_checks = bool(pl.get("id") and any(s["done"].startswith("check=") for s in gl.lifecycle_doc(project)["stages"]))
    need_blocks = mr.get("detailed_merge_status") == "merge_request_blocked"
    tasks: dict[str, tuple[Any, str]] = {
        "discussions": (gl.gl_all, f"{base}/discussions"),
        "approvals": (gl.gl, f"{base}/approvals"),
    }
    if need_checks:
        tasks["jobs"] = (gl.gl_all, f"projects/{gl.pid(project)}/pipelines/{pl['id']}/jobs")
    elif need_failed:
        tasks["failed_jobs"] = (gl.gl_all, f"projects/{gl.pid(project)}/pipelines/{pl['id']}/jobs?scope[]=failed")
    if need_blocks:
        tasks["blocks"] = (gl.gl, f"{base}/blocks")
    if len(tasks) > 1:
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futs = {k: ex.submit(fn, arg) for k, (fn, arg) in tasks.items()}
            res = {k: f.result() for k, f in futs.items()}
    else:
        res = {k: fn(arg) for k, (fn, arg) in tasks.items()}
    return res, need_failed, need_checks


def _blocker_project(b_mr: dict[str, Any], mr: dict[str, Any], project: str) -> str:
    """Project path of a GitLab blocking MR: same project when project_ids match, else references/web_url."""
    b_pid, m_pid = b_mr.get("project_id"), mr.get("project_id")
    if b_pid is not None and m_pid is not None and b_pid == m_pid:
        return project
    refs = b_mr.get("references")
    if isinstance(refs, dict) and isinstance(refs.get("full"), str) and "!" in refs["full"]:
        return refs["full"].rsplit("!", 1)[0]
    url = b_mr.get("web_url")
    if isinstance(url, str) and "/-/merge_requests/" in url:
        head = url.split("/-/merge_requests/", 1)[0]
        if "://" in head:
            _, _, rest = head.partition("://")
            if "/" in rest:
                return rest.split("/", 1)[1]
    if b_pid is not None and m_pid is not None and b_pid != m_pid:
        return ""
    return project


def _gl_discussions_counts(discussions: list[Any]) -> tuple[int, int]:
    """Count (resolvable, resolved) discussions from GitLab REST `/discussions`."""
    resolvable = resolved = 0
    for d in discussions:
        if not isinstance(d, dict):
            continue
        rnotes = [n for n in d.get("notes") or () if isinstance(n, dict) and n.get("resolvable")]
        if not rnotes:
            continue
        resolvable += 1
        if all(n.get("resolved") for n in rnotes):
            resolved += 1
    return resolvable, resolved


def _apply_gl_subfetches(
    mr: dict[str, Any], res: dict[str, Any], need_failed: bool, need_checks: bool, me: str, project: str = "",
) -> None:
    mr["_discussions"] = res["discussions"]
    unc = _nn_int(mr.get("user_notes_count"))
    if unc is not None and isinstance(mr["_discussions"], list):
        rc, rsc = _gl_discussions_counts(mr["_discussions"])
        mr["_gl_seen"] = [unc, rc, rsc]
    ap = res["approvals"]
    mr["_approved_by"] = [a["user"]["username"] for a in ap.get("approved_by", [])]
    mr["_approvals_required"] = ap.get("approvals_required") or 0
    mr["_approvals_left"] = ap.get("approvals_left") or 0
    mr["_can_approve"] = ap.get("user_can_approve", True)
    mine = [n for d in mr["_discussions"] for n in d["notes"] if n["author"]["username"] == me and (n.get("position") or {}).get("head_sha")]
    pos = max(mine, key=lambda n: n["created_at"])["position"] if mine else {}
    mr["_reviewed_sha"], mr["_reviewed_base"] = pos.get("head_sha"), pos.get("base_sha")
    if "jobs" in res:
        all_jobs = res["jobs"]
        if need_failed:
            mr["_failed_jobs"] = [
                {"name": j["name"], "stage": j["stage"], "url": j["web_url"], "id": j.get("id")}
                for j in all_jobs if j.get("status") == "failed" and not j.get("allow_failure")
            ]
        if need_checks:
            mr["_checks"] = [{"name": j["name"], "stage": j.get("stage") or "", "status": j["status"]} for j in all_jobs]
    elif "failed_jobs" in res:
        mr["_failed_jobs"] = [
            {"name": j["name"], "stage": j["stage"], "url": j["web_url"], "id": j.get("id")}
            for j in res["failed_jobs"] if not j.get("allow_failure")
        ]
    if "blocks" in res:
        open_blocks = [
            bmr for b in res["blocks"]
            if isinstance(b, dict) and isinstance(bmr := b.get("blocking_merge_request"), dict)
            and bmr.get("state") == "opened" and bmr.get("iid") is not None
        ]
        mr["_blocked_by"] = [bmr["iid"] for bmr in open_blocks]
        mr["_blocked_by_refs"] = [[_blocker_project(bmr, mr, project), bmr["iid"]] for bmr in open_blocks]  # "": another project, not said which


def mr_details(project: str, iid: Any, forge: str = "gitlab", *, gl: Any) -> dict[str, Any]:
    if forge == "github":
        return gl.gh_pr(project, iid)
    base = f"projects/{gl.pid(project)}/merge_requests/{iid}"
    mr = gl.gl(base)
    if mr["state"] == "opened":
        try:
            res, need_failed, need_checks = gl_mr_subfetches(project, base, mr, gl=gl)
        except Exception as e:
            e._gl_subfetch = True  # type: ignore[attr-defined]
            raise
        _apply_gl_subfetches(mr, res, need_failed, need_checks, gl._me(), project=project)
    return mr


def mr_fingerprint(listed: Any) -> list[Any] | None:
    """Listing fingerprint for one MR/PR; a change in any field triggers a detail refetch."""
    if not isinstance(listed, dict):
        return None
    if listed.get("updatedAt"):
        return [
            "github", listed["updatedAt"], listed.get("headRefOid"), bool(listed.get("isDraft")),
            listed.get("baseRefName"), listed.get("reviewDecision"),
        ]
    if not listed.get("updated_at"):
        return None
    ms = listed.get("milestone")
    return [
        "gitlab", listed["updated_at"], listed.get("sha"), listed.get("detailed_merge_status"),
        bool(listed.get("has_conflicts")), bool(listed.get("draft")),
        listed.get("blocking_discussions_resolved"), listed.get("target_branch"), listed.get("title"),
        ms.get("title") if isinstance(ms, dict) else None,
        sorted(str(x) for x in listed.get("labels") or []),
        sorted(str(u.get("username") or "") for u in listed.get("assignees") or [] if isinstance(u, dict)),
        sorted(str(u.get("username") or "") for u in listed.get("reviewers") or [] if isinstance(u, dict)),
    ]


def mr_reusable(mr: Any, forge: str | None = None) -> bool:
    """True when a cached MR has no live pipeline or merge check still in flight."""
    pl = (mr or {}).get("head_pipeline") or {}
    if forge == "github" and pl.get("status") == "failed":
        return False
    return (
        (mr or {}).get("state") == "opened"
        and pl.get("status") not in LIVE_PIPELINE
        and (mr or {}).get("detailed_merge_status") not in LIVE_MERGE_STATUS
    )


MERGED_FP = ["merged"]  # stands in for the listing's fingerprint: a merged PR is in no open listing


def _count(v: Any) -> int:
    return v if isinstance(v, int) else 0  # a damaged cache counts from zero


_TOMBSTONE_TTL_NS = APPROVAL_RULES_TTL * 1_000_000_000


class _TrackedMr(dict[str, Any]):
    """MR dict carrying out-of-band policy ordering metadata without altering dict keys or equality."""

    __slots__ = ("_policy_seq", "_policy_unsequenced")

    def __init__(self, data: Mapping[str, Any], *, policy_seq: int = 0, unsequenced: bool = False) -> None:
        super().__init__(data)
        self._policy_seq = policy_seq
        self._policy_unsequenced = unsequenced


def _mr_policy_meta(mr: Mapping[str, Any]) -> tuple[int, bool]:
    pseq = getattr(mr, "_policy_seq", 0)
    if not (type(pseq) is int and 0 < pseq <= _MAX_POLICY_SEQ):
        pseq = _entry_seq({"seq": mr.get("_policy_seq")})
    unseq = getattr(mr, "_policy_unsequenced", False) is True or mr.get("_policy_unsequenced") is True
    return pseq, unseq


def _same_clock_older(in_ns: int | None, in_clock: str, existing: Any) -> bool:
    """True when `existing` carries a strictly newer monotonic timestamp on the same boot clock."""
    if in_ns is None or not in_clock or not isinstance(existing, dict):
        return False
    ex_clock, ex_ns = existing.get("clock_id"), existing.get("started_ns")
    return isinstance(ex_clock, str) and ex_clock == in_clock and type(ex_ns) is int and in_ns < ex_ns


def _mr_entry_older(incoming: dict[str, Any], existing: Any) -> bool:
    """True when `existing` on disk came from a strictly newer policy (same target branch) or scan."""
    if not isinstance(existing, dict):
        return False
    in_pseq, ex_pseq = _entry_seq(incoming), _entry_seq(existing)
    in_br, ex_br = incoming.get("policy_branch"), existing.get("policy_branch")
    if isinstance(in_br, str) and in_br and in_br == ex_br:
        if ex_pseq and not in_pseq:
            return True
        if in_pseq and not ex_pseq:
            return False
        if in_pseq and ex_pseq and in_pseq != ex_pseq:
            return in_pseq < ex_pseq
    in_ns = incoming.get("started_ns")
    in_clk = incoming.get("clock_id")
    return _same_clock_older(in_ns if type(in_ns) is int else None, in_clk if isinstance(in_clk, str) else "", existing)


def _merge_mr_winner(incoming: dict[str, Any], existing: Any) -> dict[str, Any]:
    """Return `incoming`, preserving `existing`'s higher same-boot `started_ns` watermark."""
    if not isinstance(existing, dict):
        return incoming
    in_clk, ex_clk = incoming.get("clock_id"), existing.get("clock_id")
    in_ns, ex_ns = incoming.get("started_ns"), existing.get("started_ns")
    if isinstance(in_clk, str) and in_clk and in_clk == ex_clk and type(in_ns) is int and type(ex_ns) is int and ex_ns > in_ns:
        return {**incoming, "started_ns": ex_ns}
    return incoming


def _load_tombstones(disk: dict[str, Any], clock_id: str, ref_ns: int | None) -> dict[str, dict[str, Any]]:
    raw = disk.get("tombstones")
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if not (isinstance(k, str) and isinstance(v, dict)):
            continue
        clk, ns = v.get("clock_id"), v.get("started_ns")
        if not (isinstance(clk, str) and clk and type(ns) is int and ns > 0):
            continue
        if clock_id and clk != clock_id:
            continue
        if ref_ns is not None and ref_ns - ns > _TOMBSTONE_TTL_NS:
            continue
        out[k] = {"clock_id": clk, "started_ns": ns}
    return out


def _pruned_mark(disk: dict[str, Any]) -> dict[str, Any] | None:
    raw = disk.get("pruned")
    if (
        isinstance(raw, dict)
        and isinstance(raw.get("clock_id"), str) and raw["clock_id"]
        and type(raw.get("started_ns")) is int and raw["started_ns"] > 0
    ):
        return {"clock_id": raw["clock_id"], "started_ns": raw["started_ns"]}
    return None


class MrCache:
    """Per-MR forge details cache keyed by `(forge, project, iid)` and listing fingerprint."""

    def __init__(
        self,
        *,
        state: Path,
        config: dict[str, Any],
        full_scan: bool = True,
        ttl: float | None = None,
        every: int | None = None,
        force_refresh: bool = False,
        started_ns: int | None = None,
        clock_id: str = "",
    ) -> None:
        self.state = state
        self.ttl = float(config.get("mr_cache_ttl", 600) if ttl is None else ttl)
        every_n = int(config.get("mr_cache_full_every", 6) if every is None else every)
        self.full_scan = bool(full_scan)
        self.started_ns: int | None = started_ns if type(started_ns) is int and started_ns > 0 else None
        self.clock_id: str = clock_id if isinstance(clock_id, str) and clock_id and clock_id != "unknown" else ""
        self.lock = threading.Lock()
        self.hits = self.misses = 0
        self.file = state / MR_CACHE
        try:
            data = json.loads(self.file.read_text())
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        mrs = data.get("mrs")
        self.entries: dict[str, Any] = mrs if isinstance(mrs, dict) else {}
        self.scans = _count(data.get("scans")) + (1 if full_scan else 0)
        self.force = bool(force_refresh) or self.ttl <= 0
        self.policy_scope: FreshPolicyScope | None = FreshPolicyScope() if self.force else None
        self.live: set[str] = set()  # renewed by this scan: current whatever their age
        self.refresh = self.force or bool(full_scan and every_n > 0 and self.scans % every_n == 0)
        self.seen: set[str] = set()
        self.written: dict[str, Any] = {}
        self.deleted: set[str] = set()

    @staticmethod
    def key(forge: Any, project: Any, iid: Any) -> str:
        return f"{forge}:{project}#{iid}"

    def get(self, forge: str, project: str, iid: Any, fp: Any) -> dict[str, Any] | None:
        k = self.key(forge, project, iid)
        with self.lock:
            self.seen.add(k)
            e = self.entries.get(k)
            limit = min(self.ttl, GITHUB_CACHE_TTL) if forge == "github" else self.ttl
            refresh = self.refresh
            if fp == MERGED_FP:
                limit, refresh = MERGED_CACHE_TTL, self.force
            elif k in self.live:
                refresh = False
            if not (isinstance(e, dict) and isinstance(e.get("mr"), dict) and isinstance(e.get("at"), int | float)):
                e = {"at": 0}  # none yet, or a damaged one
            if refresh or not fp or e.get("fp") != fp or (k not in self.live and time.time() - e["at"] > limit):
                self.misses += 1
                return None
            self.hits += 1
            return json.loads(json.dumps(e["mr"]))

    def held(self, project: str, iid: Any, fp: Any, forge: str = "github") -> dict[str, Any] | None:
        """The open PR/MR last read at this fingerprint, and in full within RENEW_TTL, for live renewal."""
        e = self.entries.get(self.key(forge, project, iid))
        if not (isinstance(e, dict) and e.get("fp") == fp and isinstance(e.get("mr"), dict)):
            return None
        read = e.get("read")
        if not isinstance(read, int | float) or isinstance(read, bool):
            return None
        now = time.time()
        return e["mr"] if now - RENEW_TTL < read <= now else None

    def needs_renew(self, forge: str, project: str, iid: Any, fp: Any) -> dict[str, Any] | None:
        """Held open MR whose cache entry would miss (live pipeline/merge, expired TTL, or periodic refresh)."""
        mr = self.held(project, iid, fp, forge=forge)
        if mr is None:
            return None
        e = self.entries.get(self.key(forge, project, iid))
        at = e.get("at") if isinstance(e, dict) else 0
        limit = min(self.ttl, GITHUB_CACHE_TTL) if forge == "github" else self.ttl
        if not self.refresh and isinstance(at, int | float) and not isinstance(at, bool) and at > 0 and time.time() - at <= limit:
            return None
        return mr

    def put(self, forge: str, project: str, iid: Any, fp: Any, mr: dict[str, Any], *, live: bool = False) -> None:
        k = self.key(forge, project, iid)
        with self.lock:
            self.seen.add(k)
            pseq, unsequenced = _mr_policy_meta(mr)
            if live:
                self.live.add(k)
            reusable = mr_reusable(mr, forge) or fp == MERGED_FP
            if fp and (reusable or mr.get("state") == "opened"):
                # at 0: its CI or merge check is still moving, so only a renewal (gh_renew/gl_renew) makes it usable again
                now = int(time.time())
                prev = self.entries.get(k)
                read = (prev.get("read") if isinstance(prev, dict) else None) if live else now  # a renewal isn't a full read
                stored_mr = json.loads(json.dumps(mr))
                stored_mr.pop("_policy_seq", None)
                stored_mr.pop("_policy_unsequenced", None)
                entry: dict[str, Any] = {"fp": fp, "at": now if reusable else 0, "read": read, "mr": stored_mr}
                if self.started_ns is not None and self.clock_id:
                    entry["started_ns"] = self.started_ns
                    entry["clock_id"] = self.clock_id
                if forge == "github" and isinstance(tb := stored_mr.get("target_branch"), str) and tb:
                    entry["policy_branch"] = tb
                    if pseq:
                        entry["seq"] = pseq
                self.entries[k] = entry
                if unsequenced:
                    self.written.pop(k, None)
                else:
                    self.written[k] = entry
                    self.deleted.discard(k)
            elif not unsequenced:
                self.entries.pop(k, None)
                self.written.pop(k, None)
                self.deleted.add(k)

    def _apply_deletions(
        self,
        target: dict[str, Any],
        snap_deleted: set[str],
        tombstones: dict[str, dict[str, Any]],
    ) -> None:
        for k in snap_deleted:
            if _same_clock_older(self.started_ns, self.clock_id, target.get(k)):
                continue
            if _same_clock_older(self.started_ns, self.clock_id, tombstones.get(k)):
                continue
            target.pop(k, None)
            if self.started_ns is not None and self.clock_id:
                tombstones[k] = {"clock_id": self.clock_id, "started_ns": self.started_ns}

    @staticmethod
    def _pack_disk(
        scans: int, mrs: dict[str, Any], tombstones: dict[str, dict[str, Any]], pruned: dict[str, Any] | None,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {"scans": scans, "mrs": mrs}
        if tombstones:
            out["tombstones"] = tombstones
        if pruned is not None:
            out["pruned"] = pruned
        return out

    def _merge_disk(
        self,
        snap_written: dict[str, Any],
        snap_deleted: set[str],
        scans: int,
        disk: Any,
    ) -> dict[str, Any]:
        disk_obj = disk if isinstance(disk, dict) else {}
        disk_mrs = disk_obj.get("mrs")
        merged = dict(disk_mrs) if isinstance(disk_mrs, dict) else {}
        tombstones = _load_tombstones(disk_obj, self.clock_id, self.started_ns)
        pruned = _pruned_mark(disk_obj)
        self._apply_deletions(merged, snap_deleted, tombstones)
        older_pruned = _same_clock_older(self.started_ns, self.clock_id, pruned)
        for k, entry in snap_written.items():
            if k in merged:
                if _mr_entry_older(entry, merged[k]):
                    merged[k] = _merge_mr_winner(merged[k], entry)
                    continue
                merged[k] = _merge_mr_winner(entry, merged[k])
            elif older_pruned or _same_clock_older(self.started_ns, self.clock_id, tombstones.get(k)):
                continue
            else:
                merged[k] = entry
            if not _same_clock_older(self.started_ns, self.clock_id, tombstones.get(k)):
                tombstones.pop(k, None)
        disk_scans = _count(disk_obj.get("scans"))
        return self._pack_disk(max(disk_scans, scans) if self.full_scan else disk_scans, merged, tombstones, pruned)

    def _keep_pruned_entry(
        self,
        k: str,
        snap_written: dict[str, Any],
        disk_mrs: dict[str, Any],
        tombstones: dict[str, dict[str, Any]],
        older_pruned: bool,
    ) -> tuple[dict[str, Any] | None, bool]:
        if k not in snap_written:
            return (disk_mrs[k], False) if k in disk_mrs else (None, False)
        entry = snap_written[k]
        if k in disk_mrs:
            if _mr_entry_older(entry, disk_mrs[k]):
                return _merge_mr_winner(disk_mrs[k], entry), False
            return _merge_mr_winner(entry, disk_mrs[k]), True
        if older_pruned or _same_clock_older(self.started_ns, self.clock_id, tombstones.get(k)):
            return None, False
        return entry, True

    def _prune_disk(
        self,
        snap_entries: dict[str, Any],
        snap_seen: set[str],
        snap_written: dict[str, Any],
        snap_deleted: set[str],
        scans: int,
        spare: Any,
        disk: Any,
    ) -> dict[str, Any]:
        disk_obj = disk if isinstance(disk, dict) else {}
        raw_mrs = disk_obj.get("mrs")
        disk_mrs: dict[str, Any] = raw_mrs if isinstance(raw_mrs, dict) else {}
        tombstones = _load_tombstones(disk_obj, self.clock_id, self.started_ns)
        pruned = _pruned_mark(disk_obj)
        older_pruned = _same_clock_older(self.started_ns, self.clock_id, pruned)
        kept_prefix = tuple(self.key(f, p, "") for f, p in spare)
        keep: dict[str, Any] = {}
        won_keys: set[str] = set()
        for k in snap_entries:
            if k not in snap_seen and not k.startswith(kept_prefix):
                continue
            chosen, won = self._keep_pruned_entry(k, snap_written, disk_mrs, tombstones, older_pruned)
            if chosen is not None:
                keep[k] = chosen
                if won:
                    won_keys.add(k)
        keep |= {k: e for k, e in disk_mrs.items() if k not in keep and _same_clock_older(self.started_ns, self.clock_id, e)}
        self._apply_deletions(keep, snap_deleted, tombstones)
        for k in won_keys:
            if k in keep and not _same_clock_older(self.started_ns, self.clock_id, tombstones.get(k)):
                tombstones.pop(k, None)
        if self.started_ns is not None and self.clock_id and not older_pruned:
            pruned = {"clock_id": self.clock_id, "started_ns": self.started_ns}
        return self._pack_disk(max(_count(disk_obj.get("scans")), scans), keep, tombstones, pruned)

    def _read_disk(self) -> dict[str, Any] | None:
        """Read `mr_cache.json`: `{}` when absent or corrupt, or `None` on transient I/O read failure."""
        try:
            raw = self.file.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            return {}
        except OSError:
            return None
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    def save(self, prune: bool = True, spare: Any = ()) -> None:
        with self.lock:
            snap_entries = dict(self.entries)
            snap_seen = set(self.seen)
            snap_written = dict(self.written)
            snap_deleted = set(self.deleted)
            scans = self.scans

        def merge(disk: dict[str, Any]) -> dict[str, Any]:
            if prune:
                return self._prune_disk(snap_entries, snap_seen, snap_written, snap_deleted, scans, spare, disk)
            return self._merge_disk(snap_written, snap_deleted, scans, disk)

        self._save_disk(merge)

    def _save_disk(self, merge: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        """Merge a snapshot with the latest disk state under the file lock."""
        with contextlib.suppress(OSError):
            self.state.mkdir(parents=True, exist_ok=True)
            with (self.state / "mr_cache.lock").open("a+") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX)
                disk = self._read_disk()
                if disk is None:
                    return
                out = merge(disk)
                tmp = self.file.with_suffix(f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w") as fh:
                        fh.write(json.dumps(out))
                    os.replace(tmp, self.file)
                except BaseException:
                    with contextlib.suppress(OSError):
                        os.unlink(tmp)
                    raise


def cached_mr_details(
    project: str,
    iid: Any,
    forge: str,
    listed: Any,
    cache: Any,
    *,
    mr_details_fn: Any,
    full: dict[str, Any] | None = None,
) -> dict[str, Any]:
    fp = mr_fingerprint(listed) if cache is not None else None
    if cache is not None and listed is None:
        fp = MERGED_FP
    listed_full = listed.pop("_full", None) if isinstance(listed, dict) else None  # strip one-workspace pre-fetched PR from listing row
    pre = listed_full or full
    if fp and (hit := cache.get(forge, project, iid, fp)) is not None:
        return hit
    scope = getattr(cache, "policy_scope", None) if cache is not None else None
    cm = fresh_branch_policy(scope) if scope is not None and _FRESH_POLICY_SCOPE.get() is None else contextlib.nullcontext()
    with cm:
        mr = pre or mr_details_fn(project, iid, forge)
    if cache is not None and fp and (fp != MERGED_FP or mr.get("state") == "merged"):
        cache.put(forge, project, iid, fp, mr)
    return mr


def gh_api(*args: Any, gl: Any) -> Any:
    return json.loads(gl.run(["gh", *args], timeout=45, tries=3))


def gh_head_repo(p: dict[str, Any]) -> str:
    """'owner/repo' of a GitHub PR's head repository, or '' when absent (e.g. deleted fork)."""
    hr = p.get("headRepository")
    if isinstance(hr, dict):
        if nwo := hr.get("nameWithOwner"):
            return str(nwo)
        owner = (p.get("headRepositoryOwner") or {}).get("login")
        if owner and hr.get("name"):
            return f"{owner}/{hr['name']}"
    head = p.get("head")
    if isinstance(head, dict) and isinstance(repo := head.get("repo"), dict) and repo.get("full_name"):
        return str(repo["full_name"])
    return str(p.get("head_repo") or "")


def gh_matches_head_repo(pr: dict[str, Any], head_repo: str) -> bool:
    """True when a GitHub PR's head came from `head_repo` ('owner/repo', cross-repository, exact repo match)."""
    if not head_repo or (pr.get("isCrossRepository") is not True and pr.get("fork") is not True):
        return False
    hr = gh_head_repo(pr)
    return bool(hr) and hr.lower() == head_repo.lower()


def gh_deleted_fork_owner_match(pr: dict[str, Any], head_repo: str) -> bool:
    """True when a cross-repo PR's fork was deleted (headRepository is null) and its owner matches `head_repo`'s owner.
    Never sufficient on its own: callers must still verify commit ancestry (holds_tip) before trusting the match."""
    if not head_repo or (pr.get("isCrossRepository") is not True and pr.get("fork") is not True):
        return False
    if gh_head_repo(pr):
        return False
    deleted = ("headRepository" in pr and pr["headRepository"] is None) or ("head_repo" in pr and pr["head_repo"] == "")
    if not deleted:
        return False
    owner = (pr.get("headRepositoryOwner") or {}).get("login") or pr.get("head_repo_owner") or ""
    return bool(owner) and str(owner).lower() == head_repo.partition("/")[0].lower()


def gh_open_prs(project: str, *, gl: Any) -> Any:
    fields = ",".join((*GH_LIST_SCALARS, "author", "headRepository", "headRepositoryOwner"))
    args = ("pr", "list", "-R", gl.forge_repo(project), "--state", "open", "--limit", "500", "--json")
    try:
        return gl.gh(*args, f"{fields},closingIssuesReferences")
    except RuntimeError as e:
        if "Unknown JSON field" not in str(e):
            raise
        return gl.gh(*args, fields)  # gh before 2.72 (Ubuntu 24.04's own is 2.45): PRs match by branch, not by the issue they close


def gh_open_prs_with(project: str, number: Any, *, gl: Any) -> tuple[list[dict[str, Any]] | None, dict[str, Any] | None]:
    """(gh_open_prs(), gh_pr(number)) from one question: a one-workspace scan needs both. None for what it couldn't answer (over
    GH_OPEN_PRS open PRs, no such PR, an error), for the caller to ask by itself."""
    try:
        d = _gh_pr_ask(project, number, GH_OPEN_PRS_WITH_QUERY, gl=gl)
        listing = d["repository"]["openPrs"]
        prs = None if listing["pageInfo"]["hasNextPage"] else [  # as `gh pr list` says it, so both make the same fingerprint
            p | {"reviewDecision": p["reviewDecision"] or "", "closingIssuesReferences": p["closingIssuesReferences"]["nodes"]}
            for p in listing["nodes"]]
        return prs, gh_pr(project, number, gl=gl, d=d) if d["repository"]["pullRequest"] else None
    except (RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        return None, None


_KNOWN_MR_STATES = frozenset({"opened", "merged", "closed"})


def _norm_mr_state(forge: Any, item: Any, *, strict: bool = False) -> dict[str, Any] | None:
    """Normalize one forge MR/PR payload to `{state, target, sha}`; `strict=True` rejects unknown or malformed fields."""
    if not isinstance(item, dict):
        return None
    raw_state = item.get("state")
    if forge == "github":
        state = GH_STATE.get(raw_state, raw_state.lower()) if isinstance(raw_state, str) else None
        target, sha = item.get("baseRefName"), item.get("headRefOid")
    else:
        state = raw_state if isinstance(raw_state, str) else None
        target, sha = item.get("target_branch"), item.get("sha")
    if strict:
        if state not in _KNOWN_MR_STATES:
            return None
        if (target is not None and not isinstance(target, str)) or (state == "merged" and not target):
            return None
        if sha is not None and not isinstance(sha, str):
            return None
    return {"state": state, "target": target, "sha": sha}


def mr_state(forge: Any, project: str, iid: Any, *, gl: Any) -> dict[str, Any] | None:
    """`{state, target, sha}` of one MR/PR by number, or None when the forge cannot say."""
    try:
        if forge == "github":
            p = gl.gh("pr", "view", str(iid), "-R", gl.forge_repo(project), "--json", "state,baseRefName,headRefOid")
            return _norm_mr_state(forge, p)
        m = gl.gl(f"projects/{gl.pid(project)}/merge_requests/{iid}")
        return _norm_mr_state(forge, m)
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return None


def _pick_branch_mr(forge: Any, hits: Any) -> dict[str, Any] | None:
    """Validate a single-branch listing: normalized first entry, `{"state": "none"}` when empty, or None on bad payload."""
    if not isinstance(hits, list):
        return None
    if not hits:
        return {"state": "none"}
    return _norm_mr_state(forge, hits[0], strict=True)


def branch_mr_state(forge: Any, project: str, branch: str, *, gl: Any) -> dict[str, Any] | None:
    """`{state, target, sha}` of an open (else newest) MR/PR from `branch`, `{state: 'none'}` when none, or None on error."""
    try:
        if forge == "github":
            base = ("pr", "list", "-R", gl.forge_repo(project), "--head", branch,
                    "--limit", "1", "--json", "state,baseRefName,headRefOid")
            opened = _pick_branch_mr(forge, gl.gh(*base, "--state", "open"))
            if opened is None or opened["state"] != "none":
                return opened
            return _pick_branch_mr(forge, gl.gh(*base, "--state", "all"))
        pid = gl.pid(project)
        q_open = urllib.parse.urlencode({"source_branch": branch, "state": "opened", "per_page": "1"})
        opened = _pick_branch_mr(forge, gl.gl(f"projects/{pid}/merge_requests?{q_open}"))
        if opened is None or opened["state"] != "none":
            return opened
        q_all = urllib.parse.urlencode({"source_branch": branch, "state": "all", "order_by": "created_at", "per_page": "1"})
        return _pick_branch_mr(forge, gl.gl(f"projects/{pid}/merge_requests?{q_all}"))
    except (RuntimeError, ValueError, TypeError, AttributeError):
        return None


def branch_exists(forge: Any, project: str, branch: str, *, gl: Any) -> bool | None:
    """Whether `branch` still exists on the forge; None when lookup errors."""
    try:
        if forge == "github":
            gl.run(["gh", "api", *gh_host_flags(project, gl=gl), f"repos/{project}/branches/{urllib.parse.quote(branch, safe='')}", "--silent"], timeout=45)
        else:
            gl.gl(f"projects/{gl.pid(project)}/repository/branches/{urllib.parse.quote(branch, safe='')}")
        return True
    except RuntimeError as e:
        return False if getattr(e, "_gl_class", None) == "not_found" or re.search(r"\b404\b|not found", str(e), re.I) else None


def gh_check_status(c: dict[str, Any]) -> str:
    """Normalize a GitHub CheckRun / StatusContext into GitLab job status."""
    if c["__typename"] == "StatusContext":
        return {"SUCCESS": "success", "PENDING": "pending", "EXPECTED": "pending"}.get(c["state"], "failed")
    if c["status"] != "COMPLETED":
        return "running" if c["status"] == "IN_PROGRESS" else "pending"
    return {"SUCCESS": "success", "NEUTRAL": "success", "SKIPPED": "skipped"}.get(c["conclusion"], "failed")


def linked_number(v: Any) -> Any:
    return v.get("number") if isinstance(v, dict) else v


def _read_approval_rules(f: Path) -> dict[str, Any] | None:
    """Read `approval_rules.json`: `{}` when missing or corrupt, or `None` on transient I/O read failure."""
    try:
        raw = f.read_text()
    except (FileNotFoundError, UnicodeDecodeError):
        return {}
    except OSError:
        return None
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def load_approval_rules(f: Path) -> dict[str, Any]:
    data = _read_approval_rules(f)
    return data if data is not None else {}


_MAX_POLICY_SEQ = 10**18


def _entry_seq(entry: Any) -> int:
    raw = entry.get("seq") if isinstance(entry, dict) else None
    return raw if type(raw) is int and 0 < raw <= _MAX_POLICY_SEQ else 0


def _read_seq_file(seq_path: Path) -> int | None:
    """Read persisted monotonic policy sequence: 0 if absent/corrupt, or None on transient I/O failure."""
    try:
        raw = seq_path.read_text(encoding="utf-8").strip()
    except (FileNotFoundError, UnicodeDecodeError):
        return 0
    except OSError:
        return None
    if not raw or len(raw) > 32 or not (raw.isascii() and raw.isdigit()):
        return 0
    val = int(raw)
    return val if 0 < val <= _MAX_POLICY_SEQ else 0


def _write_text_atomic(dest: Path, text: str, *, state_dir_fn: Any = None) -> bool:
    tmp: Path | None = None
    try:
        if state_dir_fn is not None:
            state_dir_fn()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        candidate = dest.with_name(f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        fd = os.open(candidate, flags, 0o600)
        tmp = candidate
        try:
            fh = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with fh:
            fh.write(text)
        os.replace(tmp, dest)
        tmp = None
        return True
    except OSError:
        return False
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()


@contextlib.contextmanager
def _approval_rules_lock(f: Path, *, state_dir_fn: Any = None) -> Iterator[Any]:
    """Serialize `approval_rules.json` sequence/read/write across threads and processes."""
    with _APPROVAL_RULES_LOCK:
        fh: Any = None
        try:
            if state_dir_fn is not None:
                state_dir_fn()
            else:
                f.parent.mkdir(parents=True, exist_ok=True)
            lock_path = f.with_suffix(".lock")
            flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(lock_path, flags, 0o600)
            try:
                fh = os.fdopen(fd, "r+", encoding="utf-8")
            except BaseException:
                os.close(fd)
                raise
            fcntl.flock(fh, fcntl.LOCK_EX)
        except OSError:
            if fh is not None:
                with contextlib.suppress(OSError):
                    fh.close()
                fh = None
        try:
            yield fh
        finally:
            if fh is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    fh.close()


def _write_approval_rules(f: Path, cache: dict[str, Any], *, state_dir_fn: Any) -> bool:
    return _write_text_atomic(f, json.dumps(cache), state_dir_fn=state_dir_fn)


def _next_policy_seq(f: Path, key: str, *, state_dir_fn: Any = None) -> int:
    """Allocate a strictly increasing cross-process policy sequence, or 0 if ordering cannot be persisted."""
    del key
    file_key = str(f)
    seq_path = f.with_suffix(".seq")
    with _approval_rules_lock(f, state_dir_fn=state_dir_fn) as fh:
        if fh is None:
            return 0
        lock_seq = _read_seq_file(seq_path)
        if lock_seq is None:
            return 0
        cache = _read_approval_rules(f)
        if cache is None:
            return 0
        disk_seq = max((_entry_seq(v) for v in cache.values()), default=0)
        seq = max(lock_seq, disk_seq, _APPROVAL_RULES_SEQ.get(file_key, 0)) + 1
        if not _write_text_atomic(seq_path, f"{seq}\n", state_dir_fn=state_dir_fn):
            return 0
        _APPROVAL_RULES_SEQ[file_key] = seq
        return seq


def _authoritative_disk_entry(prev: Any) -> dict[str, Any] | None:
    """Return a copy of a valid or fail-closed cached policy entry on disk (keeping its `seq`), else None."""
    if isinstance(prev, dict) and (_valid_policy_hit(prev) or prev.get("valid") is False):
        return copy.deepcopy(prev)
    return None


def save_approval_rules(
    f: Path, key: str, entry: dict[str, Any], *, state_dir_fn: Any, seq: int | None = None,
) -> dict[str, Any]:
    """Persist `entry` when `seq` is strictly newer than disk; returns the effective entry (newer disk entry if superseded)."""
    if seq is not None and seq <= 0:
        return copy.deepcopy(entry) | {"_unsequenced": True}
    with _approval_rules_lock(f, state_dir_fn=state_dir_fn) as fh:
        if fh is None:
            return copy.deepcopy(entry) | {"_unsequenced": True}
        cache = _read_approval_rules(f)
        if cache is None:
            return copy.deepcopy(entry) | {"_unsequenced": True}
        prev = cache.get(key)
        disk_seq = _entry_seq(prev)
        if seq is not None and seq <= disk_seq:
            return _authoritative_disk_entry(prev) or (copy.deepcopy(entry) | {"_unsequenced": True})
        stored = dict(entry)
        if seq is not None:
            stored["seq"] = seq
        elif disk_seq:
            stored["seq"] = disk_seq
        if not _write_approval_rules(f, cache | {key: stored}, state_dir_fn=state_dir_fn):
            return copy.deepcopy(entry) | {"_unsequenced": True}
        return copy.deepcopy(stored)


def _preserved_on_failure(prev: Any, now: int) -> dict[str, Any] | None:
    """Retain any previously known valid or invalid branch policy as stale instead of dropping restrictions on failure."""
    if not isinstance(prev, dict):
        return None
    if _valid_policy_hit(prev):
        methods = list(prev["methods"]) if isinstance(prev["methods"], list) else None
        return {"n": prev["n"], "linear": prev["linear"], "methods": methods, "at": now, "stale": True}
    if prev.get("valid") is False:
        return {"n": None, "valid": False, "at": now, "stale": True}
    return None


def _save_failed_policy(
    f: Path, key: str, now: int, *, state_dir_fn: Any, seq: int | None = None,
) -> dict[str, Any] | None:
    """Record a failed rules read without discarding prior known restrictions on disk."""
    with _approval_rules_lock(f, state_dir_fn=state_dir_fn) as fh:
        cache = _read_approval_rules(f)
        if cache is None:
            return None
        prev = cache.get(key)
        disk_seq = _entry_seq(prev)
        preserved = _preserved_on_failure(prev, now)
        if preserved is not None and disk_seq:
            preserved["seq"] = disk_seq
        if fh is None or (seq is not None and (seq <= 0 or seq <= disk_seq)):
            return preserved
        entry: dict[str, Any] = dict(preserved) if preserved is not None else {"n": None, "at": now}
        _write_approval_rules(f, cache | {key: entry}, state_dir_fn=state_dir_fn)
        return preserved


def _single_flight[T](
    table: dict[Any, _InFlight[T]],
    guard: threading.Lock,
    key: Any,
    fn: Callable[[], T],
) -> T:
    """Run `fn` once per concurrent `key`, sharing the outcome with waiters and cleaning up on any exit."""
    with guard:
        existing = table.get(key)
        if existing is None:
            flight: _InFlight[T] = _InFlight()
            table[key] = flight
        else:
            flight = existing
    if existing is not None:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.value
    try:
        res = fn()
        flight.value = res
        return res
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        try:
            with guard:
                if table.get(key) is flight:
                    table.pop(key, None)
        finally:
            flight.done.set()


def _valid_policy_hit(hit: Any) -> bool:
    if not isinstance(hit, dict) or "methods" not in hit:
        return False
    n, linear, methods = hit.get("n"), hit.get("linear"), hit.get("methods")
    return (
        type(n) is int
        and n >= 0
        and isinstance(linear, bool)
        and (methods is None or (isinstance(methods, list) and all(isinstance(m, str) for m in methods)))
    )


def _cached_approval_rules(f: Path, key: str) -> tuple[bool, dict[str, Any] | None]:
    raw = load_approval_rules(f).get(key)
    hit = raw if isinstance(raw, dict) else {}
    at = hit.get("at")
    age = time.time() - at if isinstance(at, int | float) and not isinstance(at, bool) else float("inf")
    if hit.get("stale") is True:
        if age < APPROVAL_RULES_MISS_TTL and (_valid_policy_hit(hit) or hit.get("valid") is False):
            return True, hit
        return False, None
    if _valid_policy_hit(hit) and age < APPROVAL_RULES_TTL:
        return True, hit
    if "n" in hit and hit["n"] is None and age < APPROVAL_RULES_MISS_TTL:
        return True, (hit if hit.get("valid") is False else None)
    return False, None


def gh_branch_rules(project: str, branch: str, *, gl: Any) -> list[Any] | None:
    def _fetch() -> list[Any] | None:
        with contextlib.suppress(Exception):
            pages = gl.gh(
                "api", *gh_host_flags(project, gl=gl), "--paginate", "--slurp",
                f"repos/{project}/rules/branches/{urllib.parse.quote(branch, safe='')}?per_page=100",
            )
            if isinstance(pages, list) and all(isinstance(pg, list) for pg in pages):
                return [r for pg in pages for r in pg]
        return None

    scope = _FRESH_POLICY_SCOPE.get()
    flight_key: tuple[Any, ...] = (id(gl), project, branch, id(scope)) if scope is not None else (id(gl), project, branch)
    res = _single_flight(_BRANCH_RULES_INFLIGHT, _BRANCH_RULES_INFLIGHT_LOCK, flight_key, _fetch)
    return copy.deepcopy(res) if isinstance(res, list) else None


def _policy_cache_hit(
    f: Path,
    key: str,
    project: str,
    branch: str,
    *,
    scope: FreshPolicyScope | None,
) -> tuple[bool, dict[str, Any] | None]:
    if scope is not None:
        return scope.lookup(project, branch)
    found, cached = _cached_approval_rules(f, key)
    return found, (copy.deepcopy(cached) if isinstance(cached, dict) else None)


def gh_branch_policy(project: str, branch: str, *, gl: Any) -> dict[str, Any] | None:
    """Summary of GitHub branch rulesets on `branch`, cached in `approval_rules.json`:
    valid `{"n", "linear", "methods", "at"}` (with `"stale": True` when refresh failed and prior rules were kept),
    invalid `{"n": None, "valid": False, "at"}`, or `None` on cold fetch failure."""
    f, key = gl.STATE / "approval_rules.json", f"{project}@{branch}"
    scope = _FRESH_POLICY_SCOPE.get()
    found, cached = _policy_cache_hit(f, key, project, branch, scope=scope)
    if found:
        return cached

    def _fetch() -> dict[str, Any] | None:
        hit_now, val = _policy_cache_hit(f, key, project, branch, scope=scope)
        if hit_now:
            return val
        seq = _next_policy_seq(f, key, state_dir_fn=gl._ensure_state_dir)
        rules = gl.gh_branch_rules(project, branch)
        now = int(time.time())
        if not isinstance(rules, list):
            res = _save_failed_policy(f, key, now, state_dir_fn=gl._ensure_state_dir, seq=seq)
        else:
            pol = gh_rules_policy(rules)
            if not pol["valid"]:
                res = {"n": None, "valid": False, "at": now}
            else:
                res = {"n": pol["approvals"], "linear": pol["linear"], "methods": pol["methods"], "at": now}
            res = save_approval_rules(f, key, res, state_dir_fn=gl._ensure_state_dir, seq=seq)
        if scope is not None:
            scope.record(project, branch, res)
        return res

    flight_key: tuple[Any, ...] = (str(f), key, id(scope)) if scope is not None else (str(f), key)
    res = _single_flight(_APPROVAL_RULES_INFLIGHT, _APPROVAL_RULES_INFLIGHT_LOCK, flight_key, _fetch)
    return copy.deepcopy(res) if isinstance(res, dict) else None


def gh_required_approvals(project: str, branch: str, *, gl: Any) -> int | None:
    """Approving reviews GitHub's rulesets require on `branch`, cached in `approval_rules.json`."""
    pol = gl.gh_branch_policy(project, branch) if hasattr(gl, "gh_branch_policy") else gh_branch_policy(project, branch, gl=gl)
    return pol["n"] if isinstance(pol, dict) and type(pol.get("n")) is int else None


def approvals_needed(mr: dict[str, Any]) -> bool:
    """Whether the forge needs any approval on this MR/PR before merging."""
    return bool(
        mr.get("_approvals_required")
        or mr.get("_approvals_left")
        or mr.get("detailed_merge_status") in ("not_approved", "requested_changes")
    )


def gh_conflicts(pr: dict[str, Any]) -> bool | None:
    """GitHub can report DIRTY while mergeable is still UNKNOWN."""
    if pr.get("mergeStateStatus") == "DIRTY":
        return True
    return {"CONFLICTING": True, "MERGEABLE": False}.get(str(pr.get("mergeable") or ""))


def _gh_detailed_status(p: dict[str, Any], conflicts: bool | None, pipeline: str | None) -> tuple[str | None, bool | None]:
    mss, decision = p["mergeStateStatus"], p["reviewDecision"]
    if p["state"] != "OPEN":
        return None, bool(conflicts)
    if p.get("isInMergeQueue"):
        return "in_merge_queue", conflicts
    if conflicts is None:
        return "checking", conflicts
    if p["isDraft"]:
        return "draft_status", conflicts
    if conflicts:
        return "conflict", conflicts
    if mss == "BEHIND":
        return "need_rebase", conflicts
    if decision in ("CHANGES_REQUESTED", "REVIEW_REQUIRED"):
        return ("requested_changes" if decision == "CHANGES_REQUESTED" else "not_approved"), conflicts
    if pipeline == "running":
        return "ci_still_running", conflicts
    if mss in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
        return "mergeable", conflicts
    if mss == "BLOCKED":
        return ("ci_must_pass" if pipeline == "failed" else "blocked_status"), conflicts
    return "checking", conflicts


def gh_merge_methods(
    repo: dict[str, Any],
    *,
    linear_history: bool = False,
    allowed_methods: list[str] | None = None,
) -> list[str]:
    """The merge methods a GitHub repository and branch rules allow, your default there first ([]: it didn't say)."""
    default = str(repo.get("viewerDefaultMergeMethod") or "").lower()
    allowed = [
        m for m, k in (("merge", "mergeCommitAllowed"), ("squash", "squashMergeAllowed"), ("rebase", "rebaseMergeAllowed"))
        if repo.get(k)
    ]
    if allowed_methods is not None:
        rule_set = {m.strip().lower() for m in allowed_methods if isinstance(m, str)}
        allowed = [m for m in allowed if m in rule_set]
    if linear_history:
        allowed = [m for m in allowed if m != "merge"]
    return sorted(allowed, key=lambda m: m != default)


def _gh_policy_methods(
    repo: dict[str, Any],
    protection: dict[str, Any],
    rule_policy: dict[str, Any] | None,
) -> tuple[list[str], bool]:
    """Resolve allowed merge methods and whether repo+branch rules leave none (or an invalid ruleset)."""
    pol = rule_policy if isinstance(rule_policy, dict) else {}
    if pol.get("valid") is False:
        return [], True
    rule_methods = pol.get("methods")
    linear = bool(protection.get("requiresLinearHistory")) or bool(pol.get("linear"))
    repo_known = any(k in repo for k in ("mergeCommitAllowed", "squashMergeAllowed", "rebaseMergeAllowed"))
    methods = gh_merge_methods(repo, linear_history=linear, allowed_methods=rule_methods)
    blocked = not methods and (repo_known or rule_methods is not None or linear)
    return methods, blocked


def _gh_user(me: str, gl_me: str) -> Any:
    """A GitHub user in GitLab's shape, with the `gh` login read as the name greenlight knows you by."""
    def user(u: Any) -> dict[str, Any]:
        login = (u or {}).get("login")
        return {"username": gl_me if login == me else login or "ghost", "login": login or "ghost", "avatar_url": (u or {}).get("avatarUrl")}
    return user


def _gh_live_shape(project: str, p: dict[str, Any], repo: dict[str, Any], user: Any, *, gl: Any) -> dict[str, Any]:
    """The part of gh_pr()'s answer that comes from GH_LIVE_FIELDS and GH_REPO_FIELDS."""
    roll = ((p["commits"]["nodes"] or [{}])[0].get("commit") or {}).get("statusCheckRollup")
    pipeline = roll and GH_ROLLUP.get(roll["state"], "failed")
    reviews = [(r["state"], user(r["author"])["username"]) for r in p["latestOpinionatedReviews"]["nodes"]]
    requested = [r["requestedReviewer"].get("login") or r["requestedReviewer"].get("name") for r in p["reviewRequests"]["nodes"] if r.get("requestedReviewer")]
    status, conflicts = _gh_detailed_status(p, gh_conflicts(p), pipeline)
    contexts = (roll or {}).get("contexts", {}).get("nodes", [])
    checks = [
        {"name": c.get("name") or c.get("context"), "status": gh_check_status(c), "url": c.get("detailsUrl") or c.get("targetUrl"),
         "stage": ((((c.get("checkSuite") or {}).get("workflowRun") or {}).get("workflow") or {}).get("name") or "checks")}
        for c in contexts
    ]
    statuses = {c.get("status") for c in contexts}
    decision, base = p["reviewDecision"], p.get("baseRef") or {}
    protection = base.get("branchProtectionRule") or {}
    rule_policy = gl.gh_branch_policy(project, p["baseRefName"]) if p["state"] == "OPEN" else None
    rule_approvals = rule_policy["n"] if isinstance(rule_policy, dict) and type(rule_policy.get("n")) is int else 0
    methods, methods_blocked = _gh_policy_methods(repo, protection, rule_policy)
    rules_stale = isinstance(rule_policy, dict) and rule_policy.get("stale") is True
    policy_seq = _entry_seq(rule_policy)
    policy_unseq = isinstance(rule_policy, dict) and rule_policy.get("_unsequenced") is True
    return _TrackedMr({
        "has_conflicts": conflicts, "detailed_merge_status": status,
        "reviewers": [{"username": n} for n in dict.fromkeys(requested + [u for _, u in reviews])],
        "head_pipeline": pipeline and {"status": pipeline, "web_url": p["url"] + "/checks"},
        "target_oid": (base.get("target") or {}).get("oid"), "_approved_by": [u for s, u in reviews if s == "APPROVED"],
        "_approvals_required": max(
            (protection.get("requiredApprovingReviewCount") or 0),
            rule_approvals,
            int(decision == "REVIEW_REQUIRED"),
        ),
        "_approvals_left": int(decision == "REVIEW_REQUIRED"),
        "_default_branch": (repo["defaultBranchRef"] or {}).get("name"),
        "_merge_methods": methods,
        "_merge_methods_blocked": methods_blocked,
        "_branch_rules_stale": rules_stale,
        "_checks": checks, "_failed_jobs": [c for c in checks if c["status"] == "failed"],
        "_ci_phase": "ci_running" if "IN_PROGRESS" in statuses else "ci_queued" if "QUEUED" in statuses else None,
    }, policy_seq=policy_seq, unsequenced=policy_unseq)


def _gh_pr_ask(project: str, number: Any, query: str, *extra: str, gl: Any) -> Any:
    owner, name = project.split("/", 1)
    cmd = ["gh", "api", *gh_host_flags(project, gl=gl), "graphql", "-f", f"owner={owner}", "-f", f"name={name}",
           "-F", f"n={number}", *extra, "-f", f"query={query}"]
    return json.loads(gl.run(cmd, timeout=45, tries=3))["data"]


def _nn_int(v: Any) -> int | None:
    return v if type(v) is int and v >= 0 else None


def _gh_seen(p: dict[str, Any], reviews: str, comments: str) -> list[Any] | None:
    """[reviews, [[thread id, comment count], ...]]: neither moves updatedAt for sure, so gh_renew() compares both.
    None when any count or thread id is missing or malformed, so renewal fails closed to a full read."""
    rev, rt = p.get(reviews), p.get("reviewThreads")
    rc = _nn_int(rev.get("totalCount")) if isinstance(rev, dict) else None
    nodes = rt.get("nodes") if isinstance(rt, dict) else None
    if rc is None or not isinstance(nodes, list):
        return None
    threads: list[list[Any]] = []
    for t in nodes:
        if not isinstance(t, dict):
            return None
        conn = t.get(comments)
        tid, cc = t.get("id"), _nn_int(conn.get("totalCount")) if isinstance(conn, dict) else None
        if not isinstance(tid, str) or not tid or cc is None:
            return None
        threads.append([tid, cc])
    return [rc, threads]


def gh_pr(project: str, number: Any, *, gl: Any, d: Any = None) -> dict[str, Any]:
    """Fetch a GitHub PR via GraphQL and normalize it into the GitLab MR shape. d: GH_PR_QUERY's answer, when already asked."""
    d = d or _gh_pr_ask(project, number, GH_PR_QUERY, gl=gl)
    me, repo, p = d["viewer"]["login"], d["repository"], d["repository"]["pullRequest"]
    # every page: threads come oldest first, so an unresolved one past the first 100 would read as "all resolved" and be merged over
    all_threads, page = [*p["reviewThreads"]["nodes"]], p["reviewThreads"].get("pageInfo") or {}
    while page.get("hasNextPage"):
        more = _gh_pr_ask(project, number, GH_THREADS_QUERY, "-f", f"after={page['endCursor']}", gl=gl)["repository"]["pullRequest"]["reviewThreads"]
        all_threads, page = all_threads + more["nodes"], more["pageInfo"]
    user = _gh_user(me, gl._me())
    threads = [
        {"notes": [
            {"resolvable": True, "resolved": t["isResolved"], "author": user(f.get("author")), "body": f.get("body") or "",
             "position": {"new_path": f.get("path"), "new_line": f.get("line")}},
            {"author": user((t["last"]["nodes"] or [{}])[0].get("author"))},
        ]}
        for t in all_threads
        for f in [(t["first"]["nodes"] or [{}])[0]]
    ]
    live = _gh_live_shape(project, p, repo, user, gl=gl)
    pseq, unseq = _mr_policy_meta(live)
    return _TrackedMr({
        "iid": p["number"], "web_url": p["url"], "title": p["title"], "description": p.get("body"), "state": GH_STATE[p["state"]], "draft": p["isDraft"],
        "author": user(p["author"]),
        "assignees": [user(a) for a in p["assignees"]["nodes"]],
        "milestone": p["milestone"], "labels": [lb["name"] for lb in p["labels"]["nodes"]],
        "blocking_discussions_resolved": all(t["isResolved"] for t in all_threads),
        "source_branch": p["headRefName"], "target_branch": p["baseRefName"], "sha": p["headRefOid"], "updated_at": p["updatedAt"],
        "created_at": p.get("createdAt"), "merged_at": p.get("mergedAt"), "closed_at": p.get("closedAt"), "fork": bool(p.get("isCrossRepository")),
        "head_repo": gh_head_repo(p), "head_repo_owner": ((p.get("headRepositoryOwner") or {}).get("login") or ""),
        "_discussions": threads,
        "_can_approve": p["author"] is None or p["author"]["login"] != me,
        "_reviewed_sha": next(
            (r["commit"]["oid"] for r in reversed((p.get("myReviews") or {}).get("nodes") or [])
             if (r.get("author") or {}).get("login") == me and r.get("commit")),
            None,
        ),
        "_forge": "github",
        "_seen": _gh_seen(p | {"reviewThreads": {"nodes": all_threads}}, "myReviews", "last"),
    } | live, policy_seq=pseq, unsequenced=unseq)


def gh_live(project: str, numbers: Any, *, gl: Any) -> dict[int, dict[str, Any]]:
    """{number: GH_LIVE_FIELDS and thread states} for many PRs, a point per GH_LIVE_BATCH. A PR it couldn't read is missing."""
    owner, name = project.split("/", 1)
    todo = sorted({int(n) for n in numbers})
    out: dict[int, dict[str, Any]] = {}
    for i in range(0, len(todo), GH_LIVE_BATCH):
        batch = todo[i:i + GH_LIVE_BATCH]
        threads = "reviewThreads(first: 100) { pageInfo { hasNextPage } nodes { id isResolved comments { totalCount } } }"
        prs = "\n".join(f"pr{n}: pullRequest(number: {n}) {{ {GH_LIVE_FIELDS} reviews {{ totalCount }} {threads} }}" for n in batch)
        query = f"query($owner: String!, $name: String!) {{ viewer {{ login }} repository(owner: $owner, name: $name) {{ {GH_REPO_FIELDS}\n{prs} }} }}"
        with contextlib.suppress(RuntimeError, ValueError, KeyError, TypeError):  # the caller reads those PRs one by one
            d = json.loads(gl.run(["gh", "api", *gh_host_flags(project, gl=gl), "graphql", "-f", f"owner={owner}", "-f", f"name={name}",
                                   "-f", f"query={query}"], timeout=45))["data"]
            repo, me = d["repository"], d["viewer"]["login"]
            out |= {n: p | {"_repo": repo, "_me": me} for n in batch if isinstance(p := repo.get(f"pr{n}"), dict)}
    return out


_FORK_PR_FIELDS = "number isCrossRepository headRepository { name nameWithOwner } headRepositoryOwner { login }"


def gh_fork_candidates(nodes: list[Any], head_repo: str) -> list[dict[str, Any]]:
    """Filter PR nodes to exact `head_repo` matches or deleted-fork owner-match candidates."""
    return [p for p in nodes if isinstance(p, dict) and (gh_matches_head_repo(p, head_repo) or gh_deleted_fork_owner_match(p, head_repo))]


def _pick_branch_pr(nodes: list[Any], head_repo: str) -> tuple[int | None, bool]:
    """Return `(pr_number, is_exact)`. When `head_repo` is set, prefers exact repo match over deleted-fork owner match."""
    if not head_repo:
        return (int(nodes[0]["number"]), True) if nodes else (None, False)
    deleted_hit: int | None = None
    for node in nodes:
        if gh_matches_head_repo(node, head_repo):
            return int(node["number"]), True
        if deleted_hit is None and gh_deleted_fork_owner_match(node, head_repo):
            deleted_hit = int(node["number"])
    return deleted_hit, False


def gh_branch_prs(project: str, branches: Any, *, head_repo: str = "", gl: Any) -> dict[str, Any]:
    """{branch: its newest PR's number of any state, or None} for many head branches, a point per batch. A branch it
    couldn't ask about (including a full fork page with no exact match) is omitted."""
    owner, name = project.split("/", 1)
    todo = sorted(set(branches))
    out: dict[str, Any] = {}
    batch_size = 5 if head_repo else GH_LIVE_BATCH  # 5 * 20 = 100 nodes = 1 GraphQL point
    per_branch = 20 if head_repo else 1
    conn_body = f"pageInfo {{ hasNextPage }} nodes {{ {_FORK_PR_FIELDS} }}" if head_repo else "nodes { number }"
    for i in range(0, len(todo), batch_size):
        batch = todo[i:i + batch_size]
        heads = "\n".join(
            f"b{k}: pullRequests(headRefName: {json.dumps(b, ensure_ascii=False)}, first: {per_branch}, "
            f"orderBy: {{field: CREATED_AT, direction: DESC}}) {{ {conn_body} }}"
            for k, b in enumerate(batch)
        )
        query = f"query($owner: String!, $name: String!) {{ repository(owner: $owner, name: $name) {{ {heads} }} }}"
        with contextlib.suppress(RuntimeError, ValueError, KeyError, TypeError):  # the caller asks for those one by one
            repo = json.loads(gl.run(["gh", "api", *gh_host_flags(project, gl=gl), "graphql", "-f", f"owner={owner}", "-f", f"name={name}",
                                      "-f", f"query={query}"], timeout=45))["data"]["repository"]
            if not isinstance(repo, dict):
                continue
            for k, b in enumerate(batch):
                conn = repo.get(f"b{k}")
                if not isinstance(conn, dict):
                    continue
                nodes = conn.get("nodes")
                if not (isinstance(nodes, list) and all(isinstance(n, dict) and type(n.get("number")) is int and n["number"] > 0 for n in nodes)):
                    continue
                pick, exact = _pick_branch_pr(nodes, head_repo)
                has_more = bool((conn.get("pageInfo") or {}).get("hasNextPage"))
                if exact or not has_more:
                    out[b] = pick
    return out


def gh_find_fork_prs(project: str, branch: str, head_repo: str, *, fields: str = _FORK_PR_FIELDS,
                     states: tuple[str, ...] = (), first_only: bool = False, max_pages: int = 5,
                     gl: Any) -> tuple[list[dict[str, Any]], bool]:
    """Paginate `pullRequests(headRefName: branch)` on `project` filtering to `head_repo` (exact or deleted-fork owner
    candidate). Returns `(matches, truncated)`. When `first_only` is True, stops at the first exact match and defers any
    deleted-fork owner-only fallback until pagination completes."""
    owner, name = project.split("/", 1)
    states_arg = f"states: [{', '.join(states)}], " if states else ""
    query = (
        f"query($owner: String!, $name: String!, $branch: String!, $after: String) {{ "
        f"repository(owner: $owner, name: $name) {{ pullRequests({states_arg}headRefName: $branch, first: 100, after: $after, "
        f"orderBy: {{field: CREATED_AT, direction: DESC}}) {{ pageInfo {{ hasNextPage endCursor }} nodes {{ {fields} }} }} }} }}"
    )
    matches: list[dict[str, Any]] = []
    after: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(max_pages):
        cmd = ["gh", "api", *gh_host_flags(project, gl=gl), "graphql",
               "-f", f"owner={owner}", "-f", f"name={name}", "-f", f"branch={branch}", "-f", f"query={query}"]
        if after is not None:
            cmd += ["-f", f"after={after}"]
        data = json.loads(gl.run(cmd, timeout=45, tries=3))["data"]
        conn = (data.get("repository") or {}).get("pullRequests") or {}
        for node in conn.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            if gh_matches_head_repo(node, head_repo):
                if first_only:
                    return [node], False
                matches.append(node)
            elif gh_deleted_fork_owner_match(node, head_repo) and not (first_only and matches):
                matches.append(node)
        pi = conn.get("pageInfo") or {}
        if not pi.get("hasNextPage"):
            return matches, False
        cursor = pi.get("endCursor")
        if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
        after = cursor
    return ([] if first_only else matches), True


def _gh_renew_one(cache: MrCache, project: str, n: int, fp: Any, mr: dict[str, Any], p: dict[str, Any], *, gl: Any) -> None:
    threads, old = p["reviewThreads"], mr.get("_discussions") or []
    same = (p["state"], p["updatedAt"], p["headRefOid"], len(threads["nodes"])) == ("OPEN", mr.get("updated_at"), mr.get("sha"), len(old))
    seen = _gh_seen(p, "reviews", "comments")
    if not same or threads["pageInfo"]["hasNextPage"] or seen is None or seen != mr.get("_seen"):
        return
    resolved = [t["isResolved"] for t in threads["nodes"]]
    live = _gh_live_shape(project, p, p["_repo"], _gh_user(p["_me"], gl._me()), gl=gl)
    pseq, unseq = _mr_policy_meta(live)
    cache.put("github", project, n, fp, _TrackedMr(mr | live | {
        "_discussions": [{"notes": [d["notes"][0] | {"resolved": done}, *d["notes"][1:]]} for d, done in zip(old, resolved, strict=True)],
        "blocking_discussions_resolved": all(resolved)}, policy_seq=pseq, unsequenced=unseq), live=True)


def gh_renew(cache: MrCache, listed: dict[tuple[str, Any], Any], *, gl: Any) -> None:
    """Bring the cached open PRs whose listing hasn't changed up to date with one gh_live() question per repo. A PR it can't vouch
    for (moved since, over 100 threads, not read) keeps the cache's normal rules, so it's read in full."""
    if cache.force:
        return
    due: dict[str, dict[int, tuple[Any, dict[str, Any]]]] = {}
    for (project, iid), row in listed.items():
        fp = mr_fingerprint(row)
        if fp and fp[0] == "github" and (mr := cache.held(project, iid, fp)):
            due.setdefault(project, {})[int(iid)] = (fp, mr)
    for project, prs in due.items():
        for n, p in gh_live(project, prs, gl=gl).items():
            with contextlib.suppress(RuntimeError, KeyError, TypeError, AttributeError):  # one PR's odd answer isn't the scan's
                _gh_renew_one(cache, project, n, *prs[n], p, gl=gl)


def _gl_host_flags(project: str, *, gl: Any) -> list[str]:
    h = gitlab_host(project, gl=gl) or _public_host("glab", project, gl=gl)
    return ["--hostname", h] if h else []


def _parse_gl_iid(raw: Any) -> int | None:
    if type(raw) is int and raw > 0:
        return raw
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and len(raw) <= 18:
        val = int(raw)
        return val if val > 0 else None
    return None


def _gl_graphql_project(project: str, query: str, *, gl: Any) -> dict[str, Any] | None:
    """Execute a read-only GitLab GraphQL query and return validated `data.project`, else None."""
    with contextlib.suppress(RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        hflags = _gl_host_flags(project, gl=gl)
        payload = json.loads(gl.run(
            ["glab", "api", *hflags, "graphql", "-f", f"path={project}", "-f", f"query={query}"],
            timeout=45,
        ))
        if not isinstance(payload, dict) or payload.get("errors"):
            return None
        data = payload.get("data")
        proj = data.get("project") if isinstance(data, dict) else None
        return proj if isinstance(proj, dict) else None
    return None


def _iso_sec(raw: Any) -> int | None:
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return int(datetime.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _gl_gid_int(raw: Any) -> int | None:
    if type(raw) is int:
        return raw
    if isinstance(raw, str):
        tail = raw.rsplit("/", 1)[-1]
        if tail.isascii() and tail.isdigit() and len(tail) <= 18:
            return int(tail)
    return None


def _gl_web_origin(url: Any) -> str:
    if not isinstance(url, str) or "://" not in url:
        return ""
    parsed = urllib.parse.urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme and parsed.netloc else ""


def gl_live(project: str, numbers: Any, *, gl: Any) -> dict[int, dict[str, Any]]:
    """{iid: GL_LIVE_FIELDS} for many GitLab MRs in one batched GraphQL call per GL_LIVE_BATCH."""
    todo = sorted({int(n) for n in numbers})
    out: dict[int, dict[str, Any]] = {}
    for i in range(0, len(todo), GL_LIVE_BATCH):
        batch = todo[i:i + GL_LIVE_BATCH]
        iids_lit = ", ".join(json.dumps(str(n)) for n in batch)
        query = (
            f"query($path: ID!) {{ project(fullPath: $path) {{ "
            f"mergeRequests(iids: [{iids_lit}], first: {len(batch)}) {{ nodes {{ {GL_LIVE_FIELDS} }} }} }} }}"
        )
        proj = _gl_graphql_project(project, query, gl=gl)
        conn = proj.get("mergeRequests") if isinstance(proj, dict) else None
        nodes = conn.get("nodes") if isinstance(conn, dict) else None
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if (iid := _parse_gl_iid(node.get("iid"))) is not None:
                out[iid] = node
    return out


def _gl_live_pipeline(p: dict[str, Any], mr: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
    if "headPipeline" not in p:
        return False, None
    pl = p["headPipeline"]
    if pl is None:
        return True, None
    if not isinstance(pl, dict):
        return False, None
    pl_id = _gl_gid_int(pl.get("id"))
    status = str(pl.get("status") or "").lower()
    if pl_id is None or not status:
        return False, None
    raw_old = mr.get("head_pipeline")
    old_pl: dict[str, Any] = raw_old if isinstance(raw_old, dict) else {}
    path = pl.get("path")
    origin = _gl_web_origin(mr.get("web_url"))
    web_url = f"{origin}{path}" if isinstance(path, str) and path.startswith("/") and origin else (
        old_pl.get("web_url", "") if old_pl.get("id") == pl_id else ""
    )
    return True, {"id": pl_id, "status": status, "web_url": web_url}


def _gl_live_approvals(p: dict[str, Any]) -> tuple[list[str], int, int] | None:
    req = _nn_int(p.get("approvalsRequired"))
    left = _nn_int(p.get("approvalsLeft"))
    ab = p.get("approvedBy")
    pi = ab.get("pageInfo") if isinstance(ab, dict) else None
    nodes = ab.get("nodes") if isinstance(ab, dict) else None
    if req is None or left is None or not isinstance(pi, dict) or pi.get("hasNextPage") is not False or not isinstance(nodes, list):
        return None
    users = [u["username"] for u in nodes if isinstance(u, dict) and isinstance(u.get("username"), str) and u["username"]]
    if len(users) != len(nodes):
        return None
    return users, req, left


def _gl_pipeline_needs_full(
    new_pl: dict[str, Any] | None, mr: dict[str, Any], need_checks: bool,
) -> bool:
    raw_old = mr.get("head_pipeline")
    old_pl: dict[str, Any] = raw_old if isinstance(raw_old, dict) else {}
    new_id = new_pl["id"] if new_pl else None
    new_st = new_pl["status"] if new_pl else None
    if new_st == "failed" and (old_pl.get("id") != new_id or old_pl.get("status") != "failed" or "_failed_jobs" not in mr):
        return True
    if not need_checks:
        return False
    return old_pl.get("id") != new_id or old_pl.get("status") != new_st or new_st in LIVE_PIPELINE


def _gl_renew_one(
    cache: MrCache, project: str, n: int, fp: Any, mr: dict[str, Any], p: dict[str, Any], *, need_checks: bool,
) -> None:
    if str(p.get("state") or "").lower() != "opened":
        return
    sha = p.get("diffHeadSha")
    if not isinstance(sha, str) or not sha or sha != mr.get("sha"):
        return
    upd_new, upd_old = _iso_sec(p.get("updatedAt")), _iso_sec(mr.get("updated_at"))
    if upd_new is None or upd_old is None or upd_new != upd_old:
        return
    if not isinstance(p.get("conflicts"), bool) or not isinstance(p.get("draft"), bool):
        return
    seen = [_nn_int(p.get("userNotesCount")), _nn_int(p.get("resolvableDiscussionsCount")), _nn_int(p.get("resolvedDiscussionsCount"))]
    if any(v is None for v in seen) or seen != mr.get("_gl_seen"):
        return
    approvals = _gl_live_approvals(p)
    dms_raw = p.get("detailedMergeStatus")
    dms = GL_DETAILED_MERGE_STATUS.get(dms_raw) if isinstance(dms_raw, str) else None
    if approvals is None or not dms:
        return
    if dms == "merge_request_blocked":
        return
    pl_ok, new_pl = _gl_live_pipeline(p, mr)
    if not pl_ok or _gl_pipeline_needs_full(new_pl, mr, need_checks):
        return
    approved_by, req, left = approvals
    updated = dict(mr) | {
        "head_pipeline": new_pl,
        "detailed_merge_status": dms,
        "has_conflicts": p["conflicts"],
        "draft": p["draft"],
        "blocking_discussions_resolved": seen[1] == seen[2],
        "_approved_by": approved_by,
        "_approvals_required": req,
        "_approvals_left": left,
    }
    if not new_pl or new_pl["status"] != "failed":
        updated.pop("_failed_jobs", None)
    updated.pop("_blocked_by", None)
    updated.pop("_blocked_by_refs", None)
    cache.put("gitlab", project, n, fp, updated, live=True)


def gl_renew(cache: MrCache, listed: dict[tuple[str, Any], Any], *, gl: Any) -> None:
    """Refresh held GitLab MRs whose cache entry would miss (live pipeline, expired TTL, periodic refresh)
    in one batched GraphQL call per project. Any MR it cannot vouch for falls back to full `mr_details()`."""
    if cache.force:
        return
    due: dict[str, dict[int, tuple[Any, dict[str, Any]]]] = {}
    for (project, iid), row in listed.items():
        fp = mr_fingerprint(row)
        if fp and fp[0] == "gitlab" and (mr := cache.needs_renew("gitlab", project, iid, fp)):
            if isinstance(mr.get("_gl_seen"), list):
                due.setdefault(project, {})[int(iid)] = (fp, mr)
    for project, mrs in due.items():
        with contextlib.suppress(RuntimeError, ValueError, KeyError, TypeError, AttributeError, OSError):
            need_checks = any(s["done"].startswith("check=") for s in gl.lifecycle_doc(project)["stages"])
            for n, p in gl_live(project, mrs, gl=gl).items():
                with contextlib.suppress(RuntimeError, KeyError, TypeError, AttributeError):
                    _gl_renew_one(cache, project, n, *mrs[n], p, need_checks=need_checks)


def gl_branch_mrs(project: str, branches: Any, *, gl: Any) -> dict[str, int | None]:
    """{branch: newest MR iid of any state, or None} for many GitLab source branches in one GraphQL call per batch."""
    todo = sorted({str(b) for b in branches if b})
    out: dict[str, int | None] = {}
    for i in range(0, len(todo), GL_LIVE_BATCH):
        batch = todo[i:i + GL_LIVE_BATCH]
        b_lit = ", ".join(json.dumps(b, ensure_ascii=False) for b in batch)
        query = (
            f"query($path: ID!) {{ project(fullPath: $path) {{ "
            f"mergeRequests(sourceBranches: [{b_lit}], first: 100) {{ "
            f"pageInfo {{ hasNextPage }} nodes {{ iid sourceBranch createdAt }} }} }} }}"
        )
        proj = _gl_graphql_project(project, query, gl=gl)
        conn = proj.get("mergeRequests") if isinstance(proj, dict) else None
        pi = conn.get("pageInfo") if isinstance(conn, dict) else None
        nodes = conn.get("nodes") if isinstance(conn, dict) else None
        if not isinstance(pi, dict) or pi.get("hasNextPage") is not False or not isinstance(nodes, list):
            continue
        parsed = _newest_gl_branch_iids(batch, nodes)
        if parsed is not None:
            out |= parsed
    return out


def _newest_gl_branch_iids(batch: list[str], nodes: list[Any]) -> dict[str, int | None] | None:
    best: dict[str, tuple[str, int]] = {}
    for node in nodes:
        if not isinstance(node, dict):
            return None
        br = node.get("sourceBranch")
        iid = _parse_gl_iid(node.get("iid"))
        if not isinstance(br, str) or not br or iid is None:
            return None
        stamp = str(node.get("createdAt") or "")
        prev = best.get(br)
        if prev is None or (stamp, iid) > prev:
            best[br] = (stamp, iid)
    return {b: (best[b][1] if b in best else None) for b in batch}
