"""Tests for greenlight.RowScanner.by_branch() negative/TTL caching, HEAD invalidation, and concurrent mr_cache.json saves."""
from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from unittest import mock

import greenlight


def _git(path: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GIT_AUTHOR_NAME": "tester",
        "GIT_AUTHOR_EMAIL": "tester",
        "GIT_COMMITTER_NAME": "tester",
        "GIT_COMMITTER_EMAIL": "tester",
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    return subprocess.run(
        ["git", "-C", str(path), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _init_branch_repo(tmp_path: Path, branch: str = "wip-local") -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    _git(repo, "checkout", "-q", "-b", branch)
    _git(repo, "commit", "-q", "--allow-empty", "-m", "wip 1")
    return repo, _git(repo, "rev-parse", "HEAD")


def _row(repo: Path, branch: str = "wip-local", forge: str = "github") -> dict:
    return {
        "id": f"id-{branch}",
        "repo_id": "r1",
        "path": str(repo),
        "branch": branch,
        "forge": forge,
        "project": "octo/app",
        "linked_mr": None,
        "comment": "",
        "goal": "",
        "_base_branch": "main",
    }


def test_by_branch_caches_none_miss_and_invalidates_on_head_change(gl_home, tmp_path, monkeypatch):
    repo, sha1 = _init_branch_repo(tmp_path, "wip-local")
    row = _row(repo, "wip-local")
    gh_calls: list[tuple] = []
    prs: dict[str, int] = {}

    def fake_gh(*args):
        gh_calls.append(args)
        head = args[args.index("--head") + 1]
        return [{"number": prs[head]}] if head in prs else []

    monkeypatch.setattr(greenlight, "gh", fake_gh)

    # Scan 1: cold cache -> calls gh once, caches None miss for sha1
    c1 = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s1 = greenlight.RowScanner(({}, {}, {}, {}), c1, {}, {}, {}, True)
    assert s1.find_mr(row) is None
    assert len(gh_calls) == 1
    c1.save(prune=True)

    disk = json.loads((gl_home / greenlight.MR_CACHE).read_text())
    ent = disk["branches"]["github:octo/app:wip-local"]
    assert ent["sha"] == sha1 and ent["iid"] is None

    # Scan 2: same HEAD within TTL -> 0 gh calls (negative cache hit)
    c2 = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s2 = greenlight.RowScanner(({}, {}, {}, {}), c2, {}, {}, {}, True)
    assert s2.find_mr(row) is None
    assert len(gh_calls) == 1
    assert c2.branch_hits == 1 and c2.branch_misses == 0

    # New local commit -> HEAD SHA changes -> immediate invalidation & re-query
    _git(repo, "commit", "-q", "--allow-empty", "-m", "wip 2")
    sha2 = _git(repo, "rev-parse", "HEAD")
    assert sha2 != sha1
    prs["wip-local"] = 42
    monkeypatch.setattr(
        greenlight,
        "mr_details",
        lambda proj, iid, forge="gitlab": {
            "iid": iid,
            "state": "merged",
            "sha": sha2,
            "target_branch": "main",
            "_default_branch": "main",
            "author": {"username": greenlight._me()},
        },
    )
    c3 = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s3 = greenlight.RowScanner(({}, {}, {}, {}), c3, {}, {}, {}, True)
    mr = s3.find_mr(row)
    assert mr is not None and mr["iid"] == 42
    assert len(gh_calls) == 2
    c3.save(prune=True)

    # Scan 4: positive by_branch hit cached for sha2 -> 0 gh pr list calls
    c4 = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s4 = greenlight.RowScanner(({}, {}, {}, {}), c4, {}, {}, {}, True)
    mr2 = s4.find_mr(row)
    assert mr2 is not None and mr2["iid"] == 42
    assert len(gh_calls) == 2


def test_by_branch_invalidated_by_ttl_fresh_and_open_by_branch(gl_home, tmp_path, monkeypatch):
    repo, sha1 = _init_branch_repo(tmp_path, "feat-ttl")
    row = _row(repo, "feat-ttl")
    gh_calls: list[tuple] = []
    state = {"pr": None}

    def fake_gh(*args):
        gh_calls.append(args)
        return [{"number": state["pr"]}] if state["pr"] else []

    monkeypatch.setattr(greenlight, "gh", fake_gh)
    monkeypatch.setattr(
        greenlight,
        "mr_details",
        lambda proj, iid, forge="gitlab": {
            "iid": iid,
            "state": "opened" if state.get("open") else "merged",
            "sha": sha1,
            "target_branch": "main",
            "_default_branch": "main",
            "author": {"username": greenlight._me()},
        },
    )

    # Prime negative cache for sha1
    c1 = greenlight.MrCache(full_scan=True, branch_ttl=300)
    assert greenlight.RowScanner(({}, {}, {}, {}), c1, {}, {}, {}, True).find_mr(row) is None
    c1.save(prune=True)
    assert len(gh_calls) == 1

    # force_refresh (--fresh) bypasses negative cache
    c_fresh = greenlight.MrCache(full_scan=True, force_refresh=True, branch_ttl=300)
    assert greenlight.RowScanner(({}, {}, {}, {}), c_fresh, {}, {}, {}, True).find_mr(row) is None
    assert len(gh_calls) == 2

    # TTL expiry forces re-query
    raw = json.loads((gl_home / greenlight.MR_CACHE).read_text())
    raw["branches"]["github:octo/app:feat-ttl"]["at"] = time.time() - 600
    (gl_home / greenlight.MR_CACHE).write_text(json.dumps(raw))
    c_exp = greenlight.MrCache(full_scan=True, branch_ttl=300)
    assert greenlight.RowScanner(({}, {}, {}, {}), c_exp, {}, {}, {}, True).find_mr(row) is None
    c_exp.save(prune=True)
    assert len(gh_calls) == 3

    # open_by_branch sees a newly opened PR at the SAME sha1 -> immediately invalidates cached None
    state["pr"], state["open"] = 77, True
    c_open = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s_open = greenlight.RowScanner(({("octo/app", "feat-ttl"): 77}, {}, {}, {}), c_open, {}, {}, {}, True)
    mr_open = s_open.find_mr(row)
    assert mr_open is not None and mr_open["iid"] == 77
    assert len(gh_calls) == 3
    c_open.save(prune=True)
    assert "github:octo/app:feat-ttl" not in json.loads((gl_home / greenlight.MR_CACHE).read_text())["branches"]

    # PR #77 merges at the SAME sha1 (no longer in open_by_branch): must NOT hit stale None; queries forge and finds #77
    state["open"] = False
    c_merged = greenlight.MrCache(full_scan=True, branch_ttl=300)
    s_merged = greenlight.RowScanner(({}, {}, {}, {}), c_merged, {}, {}, {}, True)
    mr_merged = s_merged.find_mr(row)
    assert mr_merged is not None and mr_merged["iid"] == 77 and mr_merged["state"] == "merged"
    assert len(gh_calls) == 4


def test_mr_cache_concurrent_branch_saves_are_atomic(gl_home):
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)
            for j in range(10):
                cache = greenlight.MrCache(full_scan=False, branch_ttl=300)
                cache.put_branch("github", "octo/app", f"b-{idx}-{j}", f"sha-{idx}-{j}", None if j % 2 else j + 1)
                cache.save(prune=False)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, errors
    data = json.loads((gl_home / greenlight.MR_CACHE).read_text())
    assert isinstance(data.get("branches"), dict)
    assert len(data["branches"]) == 60
    assert not list(gl_home.glob("mr_cache.*.tmp"))


def test_cache_replaces_invalid_data_privately_and_cleans_up_failed_replace(gl_home):
    cache = greenlight.MrCache()
    cache.file.write_bytes(b"\xff")
    cache.put_not_found("github:octo/app:1")
    cache.save(prune=False)
    before = cache.file.read_bytes()
    assert "github:octo/app:1" in json.loads(before)["not_found"]
    assert cache.file.stat().st_mode & 0o777 == 0o600

    cache.clear_not_found("github:octo/app:1")
    with mock.patch("os.replace", side_effect=OSError("disk full")) as replace:
        cache.save()
    replace.assert_called_once()
    assert cache.file.read_bytes() == before
    assert not list(gl_home.glob("mr_cache.*.tmp"))


def test_prune_spares_unseen_branch_and_not_found_entries_until_ttl(gl_home):
    ttl = greenlight.NOT_FOUND_CACHE_TTL
    with mock.patch.object(time, "time", return_value=100):
        cache = greenlight.MrCache(branch_ttl=ttl)
        for project in ("keep", "drop"):
            cache.put_branch("github", project, "topic", "sha", None)
            cache.put_not_found(f"github:{project}:1")
        cache.save(prune=False)

    for age in (ttl, ttl + 1):
        with mock.patch.object(time, "time", return_value=100 + age):
            cache = greenlight.MrCache(branch_ttl=ttl)
            cache.save(spare=[("github", "keep")])
        data = json.loads(cache.file.read_text())
        assert list(data["branches"]) == (["github:keep:topic"] if age == ttl else [])
        assert list(data.get("not_found", {})) == (["github:keep:1"] if age == ttl else [])


def test_batch_repo_branch_info_populates_heads_out(gl_home, tmp_path):
    repo, sha = _init_branch_repo(tmp_path, "feat/batch-sha")
    heads: dict[str, dict[str, str]] = {}
    info = greenlight._batch_repo_branch_info([{"repo_id": "r1", "path": str(repo)}], heads_out=heads)
    upstreams, gone = info["r1"]
    assert upstreams == {} and gone["feat/batch-sha"] is False
    assert heads["r1"]["feat/batch-sha"] == sha
    with mock.patch.object(greenlight.ade_common, "git", side_effect=AssertionError("should use batched head")):
        greenlight._SCAN_BRANCH_INFO.heads_by_repo = heads
        try:
            assert greenlight._local_head_sha({"repo_id": "r1", "path": str(repo), "branch": "feat/batch-sha"}) == sha
        finally:
            greenlight._SCAN_BRANCH_INFO.heads_by_repo = None
