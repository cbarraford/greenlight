"""Read-only Orca source for importing repos and workspace goals.

The native backend owns all live workspace operations. Orca is contacted only
when the user imports existing data, or during the optional first-run import.
"""
NAME = "orca"


def _gl():
    import greenlight  # here, not at the top: greenlight imports ade, which imports the backends
    return greenlight


def worktrees():
    return _gl().orca_cli("worktree", "ps", "--limit", "10000")["worktrees"]


def repos():
    return _gl().orca_cli("repo", "list")


def project_setups(tries=2):
    """Orca's project setups (each checkout's id, repoId, displayName, path, hostId, projectId);
    None when Orca didn't answer, after a second try."""
    gl = _gl()
    for _ in range(tries):
        try:
            return [s for s in gl.orca_cli("project", "setups", timeout=20).get("setups") or [] if isinstance(s, dict)]
        except Exception:  # noqa: BLE001 - a blip, or an Orca without them: the caller decides
            pass
    gl.diag.event("placement", op="setups", err="unverified")
    return None
