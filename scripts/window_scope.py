"""The chat window's project pick ($GREENLIGHT_ONLY, the app's `chat.py send --only`): what Chief may see in that window.

Shared by dash.py (the BOARD, `dash.py forge`), peers.py (`peers.py boards`) and chat.py (CONTEXT memory notes). The pick
is {"paths": the window's worktrees, "repos": its projects' ADE repo names} (a bare list: paths only); no pick is every project.
"""
import json
import os
import re

_PRIMARY_CHAT_DIR_RE = re.compile(r"^chat(?:-phone)?(?:-tab-[1-9][0-9]{0,9})?$")


def shared_tabs_scope_error(home_dir: str) -> str | None:
    """Return why this process may not access shared host chat tabs, or None when allowed.

    Shared tabs belong to the host's unscoped primary Center window and paired phone.
    Project-scoped Chiefs ($GREENLIGHT_ONLY) and secondary Center windows (CHAT_DIR or
    GREENLIGHT_CHAT_DIR outside the host's primary chat/chat-phone tab dirs) are refused.
    """
    if os.environ.get("GREENLIGHT_ONLY"):
        return "Shared chat tabs aren't available in a project-scoped Chief window."
    home_real = os.path.realpath(os.path.expanduser(home_dir))
    for var in ("GREENLIGHT_CHAT_DIR", "CHAT_DIR"):
        raw = os.environ.get(var)
        if not raw:
            continue
        expanded = os.path.expanduser(raw)
        cur = os.path.realpath(expanded)
        if (
            not _PRIMARY_CHAT_DIR_RE.fullmatch(os.path.basename(os.path.normpath(expanded)))
            or os.path.dirname(cur) != home_real
            or not _PRIMARY_CHAT_DIR_RE.fullmatch(os.path.basename(cur))
        ):
            return "Shared chat tabs aren't available in a secondary Chief window."
    return None


def window_only(only=None):
    """The window as {"paths", "repos"}: `only` as given, else $GREENLIGHT_ONLY. None: every project (no window, or
    False: `--all`, the user asked past it). Raises ValueError on a pick that isn't a JSON list or object."""
    if only is False:
        return None
    if only is None:
        raw = os.environ.get("GREENLIGHT_ONLY")
        if not raw:
            return None
        only = json.loads(raw)
    if isinstance(only, list):
        return {"paths": only, "repos": []}
    if isinstance(only, dict):
        return {"paths": only.get("paths") or [], "repos": only.get("repos") or []}
    raise ValueError("GREENLIGHT_ONLY must be a JSON list or object")


def repo_of(r):
    """A row's ADE repo name: the live one (`repo`), else its main checkout's folder (a scan row's `repo_id`)."""
    return r.get("repo") or os.path.basename(str(r.get("repo_id") or "").rstrip("/"))


def in_window(r, scope):
    """A row (a scan's or a peer's) in the window: one of its worktrees, or in one of its repos (made after it listed them)."""
    repo = repo_of(r)
    return r.get("path") in scope["paths"] or bool(repo) and repo in scope["repos"]


def project_in(project, inside):
    """A forge project (`group/sub/repo`) is in the window's projects (window_projects' `inside`): by its path, or by its last
    part against a bare repo name there. Case doesn't count: a forge's canonical case and a remote URL's can differ."""
    p = (project or "").lower()
    low = {x.lower() for x in inside}
    return bool(p) and (p in low or p.rsplit("/", 1)[-1] in {x for x in low if "/" not in x})


def window_projects(rows, scope):
    """(inside, outside), sorted. inside: the forge projects of the window's rows, plus its repos' bare names that no such
    project already ends in (a repo with no workspace yet: matched by name). outside: every other project the rows know."""
    full = {r["project"] for r in rows if r.get("project") and in_window(r, scope)}
    tails = {p.rsplit("/", 1)[-1].lower() for p in full if "/" in p}
    inside = full | {x for x in scope["repos"] if x and x.lower() not in tails}
    outside = {r["project"] for r in rows if r.get("project") and not project_in(r["project"], inside)}
    return sorted(inside), sorted(outside)
