"""Unit tests for Tier-0 `scripts/_gl/` foundation modules: paths, state_io, config_store, proc."""
from __future__ import annotations

import builtins
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from _gl import config_store, paths, proc, state_io


# ---- paths.py ----


def test_paths_home_and_state_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "custom-gl"
    monkeypatch.setenv("GREENLIGHT_HOME", str(target))
    assert paths.home() == target
    assert paths.state_path() == target
    assert paths.state_path("diag", "events.jsonl") == target / "diag" / "events.jsonl"

    ensured = paths.ensure_home()
    assert ensured == target
    assert target.is_dir()
    assert stat.S_IMODE(target.stat().st_mode) == 0o700

    monkeypatch.delenv("GREENLIGHT_HOME", raising=False)
    assert paths.home() == Path.home() / ".greenlight"


def test_dynamic_greenlight_home_across_migrated_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import stacks
    import trust

    h1 = tmp_path / "home1"
    h2 = tmp_path / "home2"
    h1.mkdir()
    h2.mkdir()

    monkeypatch.setenv("GREENLIGHT_HOME", str(h1))
    assert h1 == stacks.STATE
    assert h1 / "stacks.json" == stacks.FILE
    assert h1 / "trusted_playbooks.json" == trust.STORE

    monkeypatch.setenv("GREENLIGHT_HOME", str(h2))
    assert h2 == stacks.STATE
    assert h2 / "stacks.json" == stacks.FILE
    assert h2 / "trusted_playbooks.json" == trust.STORE


# ---- state_io.py extensions ----


def test_write_private_atomic_permissions_and_replace(tmp_path: Path) -> None:
    dest = tmp_path / "sub" / "secret.json"
    state_io.write_private_atomic(dest, '{"k": 1}\n')
    assert dest.read_text(encoding="utf-8") == '{"k": 1}\n'
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600

    state_io.write_private_atomic(dest, '{"k": 2}\n', mode=0o600)
    assert dest.read_text(encoding="utf-8") == '{"k": 2}\n'


def test_append_jsonl_locked(tmp_path: Path) -> None:
    jl = tmp_path / "events.jsonl"
    state_io.append_jsonl_locked(jl, {"a": 1})
    state_io.append_jsonl_locked(jl, {"b": 2}, lock_path=tmp_path / "events.lock")
    assert stat.S_IMODE(jl.stat().st_mode) == 0o600
    assert [json.loads(line) for line in jl.read_text(encoding="utf-8").splitlines()] == [{"a": 1}, {"b": 2}]


def test_append_jsonl_locked_refuses_symlink(tmp_path: Path) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        pytest.skip("O_NOFOLLOW unavailable on this platform")
    real = tmp_path / "real.jsonl"
    real.write_text("", encoding="utf-8")
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    with pytest.raises(OSError):
        state_io.append_jsonl_locked(link, {"x": 1})


def test_append_jsonl_locked_retries_after_concurrent_rotation(tmp_path: Path) -> None:
    import fcntl
    import threading
    import time

    jl = tmp_path / "rotate.jsonl"
    jl.write_text('{"before":1}\n', encoding="utf-8")
    started = threading.Event()
    errors: list[BaseException] = []

    def _writer() -> None:
        started.set()
        try:
            state_io.append_jsonl_locked(jl, {"after": 2})
        except BaseException as exc:
            errors.append(exc)

    with open(jl, "a", encoding="utf-8") as old_fh:
        fcntl.flock(old_fh, fcntl.LOCK_EX)
        t = threading.Thread(target=_writer)
        t.start()
        assert started.wait(timeout=2.0)
        # Wait briefly so the writer opens old_fh's inode and blocks on flock, then atomically replace jl.
        time.sleep(0.05)
        fresh = tmp_path / "fresh.jsonl"
        fresh.write_text('{"rotated":true}\n', encoding="utf-8")
        os.replace(fresh, jl)
        fcntl.flock(old_fh, fcntl.LOCK_UN)
    t.join(timeout=5.0)
    assert not t.is_alive() and not errors
    assert [json.loads(line) for line in jl.read_text(encoding="utf-8").splitlines()] == [{"rotated": True}, {"after": 2}]

    # Persistent rotation/mismatch raises OSError after bounded retries instead of looping forever.
    with mock.patch("os.lstat", side_effect=FileNotFoundError("vanished")), pytest.raises(OSError, match="rotated repeatedly"):
        state_io.append_jsonl_locked(jl, {"never": 3})


def test_stat_cached_json_hits_invalidates_and_isolates(tmp_path: Path) -> None:
    p = tmp_path / "data.json"
    state_io.clear_json_cache()
    assert state_io.stat_cached_json(p, default={"empty": True}) == {"empty": True}

    p.write_text('{"v": 1, "nested": [1]}', encoding="utf-8")
    first = state_io.stat_cached_json(p)
    assert first == {"v": 1, "nested": [1]}
    # Mutating returned copy must not corrupt cached object.
    first["nested"].append(99)
    assert state_io.stat_cached_json(p) == {"v": 1, "nested": [1]}

    # Updating file content/size invalidates cache.
    p.write_text('{"v": 2, "nested": [1, 2]}', encoding="utf-8")
    assert state_io.stat_cached_json(p) == {"v": 2, "nested": [1, 2]}

    # Same-size atomic replacement with identical mtime_ns must still invalidate via st_ino.
    p.write_text('{"v": 1}', encoding="utf-8")
    orig_st = p.stat()
    assert state_io.stat_cached_json(p) == {"v": 1}
    tmp_swap = tmp_path / "swap.json"
    tmp_swap.write_text('{"v": 9}', encoding="utf-8")
    os.utime(tmp_swap, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    os.replace(tmp_swap, p)
    assert p.stat().st_mtime_ns == orig_st.st_mtime_ns and p.stat().st_size == orig_st.st_size
    assert state_io.stat_cached_json(p) == {"v": 9}

    # Corrupt file falls back to default and evicts cache.
    p.write_text("{corrupt-json", encoding="utf-8")
    assert state_io.stat_cached_json(p, default="fallback") == "fallback"

    # Explicit clear works for one path and all paths.
    p.write_text('{"v": 3}', encoding="utf-8")
    assert state_io.stat_cached_json(p) == {"v": 3}
    state_io.clear_json_cache(p)
    state_io.clear_json_cache()


def test_state_io_slots_and_pid_helpers(tmp_path: Path) -> None:
    assert not state_io.pid_alive(0)
    assert not state_io.pid_alive(-1)
    assert state_io.pid_alive(os.getpid())

    slot = tmp_path / "single.lock"
    with state_io.try_acquire_slot_dir(slot, label="unit") as acquired:
        assert acquired is True
        assert state_io.read_slot_pid(slot) == os.getpid()
        with state_io.try_acquire_slot_dir(slot, label="second") as acquired2:
            assert acquired2 is False
    assert not slot.exists()

    # Legacy pid file and dead-PID reclaim
    dead_slot = tmp_path / "dead.lock"
    dead_slot.mkdir()
    (dead_slot / "pid").write_text("99999999", encoding="utf-8")
    assert state_io.read_slot_pid(dead_slot) == 99999999
    assert state_io.reclaim_slot_if_dead(dead_slot) is True
    assert not dead_slot.exists()

    # Orphan empty dir older than orphan_secs is reclaimed
    orphan = tmp_path / "orphan.lock"
    orphan.mkdir()
    assert state_io.reclaim_slot_if_dead(orphan, orphan_secs=-1.0) is True
    assert not orphan.exists()


# ---- config_store.py ----


def test_config_store_read_defaults_and_section(gl_home: Path) -> None:
    cfg = config_store.config()
    assert cfg["merge_method"] == "merge"
    assert cfg["forge_concurrency"] == 8
    assert config_store.get_section("merge_method") == "merge"
    assert config_store.get_section("nonexistent_section", {"d": 1}) == {"d": 1}

    # Mutating returned dict does not pollute defaults/cache.
    cfg["agents"].append("mutated")
    assert "mutated" not in config_store.config()["agents"]

    # Non-dict JSON falls back to defaults.
    (gl_home / "config.json").write_text("[1, 2, 3]", encoding="utf-8")
    assert config_store.config()["merge_method"] == "merge"


def test_config_store_update_dict_and_callable(gl_home: Path) -> None:
    merged = config_store.update({"merge_method": "squash", "forge_concurrency": 4})
    assert merged["merge_method"] == "squash"
    assert merged["forge_concurrency"] == 4
    cfg_file = gl_home / "config.json"
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
    assert json.loads(cfg_file.read_text(encoding="utf-8")) == {
        "merge_method": "squash",
        "forge_concurrency": 4,
    }

    # Callable mutating in place (returning None).
    def _mutate(raw: dict) -> None:
        raw["auto_merge"] = True

    merged2 = config_store.update(_mutate)
    assert merged2["auto_merge"] is True
    assert merged2["merge_method"] == "squash"

    # Callable returning a replacement dict.
    merged3 = config_store.update(lambda raw: {**raw, "name": "gl-test"})
    assert merged3["name"] == "gl-test"

    # Validation errors on bad inputs or corrupt disk file.
    with pytest.raises(TypeError):
        config_store.update("not-a-dict")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        config_store.update(lambda _: ["not-a-dict"])  # type: ignore[arg-type, return-value]

    cfg_file.write_text("{broken", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid"):
        config_store.update({"name": "x"})

    cfg_file.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        config_store.update({"name": "x"})

    cfg_file.write_text("null", encoding="utf-8")
    with pytest.raises(ValueError, match="JSON object"):
        config_store.update({"name": "x"})


def test_config_store_validate_config() -> None:
    assert config_store.validate_config({"merge_method": "squash", "forge_concurrency": 4, "auto_merge": True}) == []
    assert config_store.validate_config({"intake": None, "system_one": "local", "finish_first": {"enabled": True}}) == []

    bad_root = config_store.validate_config(["not", "a", "dict"])
    assert len(bad_root) == 1 and "JSON object" in bad_root[0]

    warns = config_store.validate_config({
        "unknown_typo_key": 123,
        "forge_concurrency": "eight",
        "mr_cache_full_every": True,  # bool must not pass as int
        "auto_merge": "yes",
        123: "non-str",
    })
    assert any("unknown_typo_key" in w for w in warns)
    assert any("forge_concurrency" in w for w in warns)
    assert any("mr_cache_full_every" in w for w in warns)
    assert any("auto_merge" in w for w in warns)
    assert any("non-string" in w for w in warns)

    assert config_store.validate_config({"agents": ["codex", "claude-code"], "harnesses": {"codex": {"model": "x"}}}) == []
    warns = config_store.validate_config({"agents": ["codx"], "harnesses": {"codex": True}})
    assert len(warns) == 2 and "'codx'" in warns[0] and "'codex' must hold an object" in warns[1]

    assert config_store.validate_config({"microticks": {"poll": False}, "conflict_radar": {"buffer": 3}, "context_k": 5,
                                         "by_branch_cache_ttl": 60, "stale_forge_max_secs": 900.5}) == []  # each is read somewhere

    warns = config_store.validate_config({"peers": ["buildbox", "192.0.2.10", "dev@buildbox", 3]})
    assert len(warns) == 2 and "'dev@buildbox' isn't an ssh host alias" in warns[0]


def test_config_store_hook_relay_schema(gl_home: Path) -> None:
    assert config_store.validate_config({"hook_relay": {"enabled": True}}) == []
    assert config_store.validate_config({"hook_relay": {"enabled": False}}) == []
    assert config_store.validate_config({"hook_relay": {}}) == []
    assert config_store.usable({"hook_relay": {"enabled": True}}) == {"hook_relay": {"enabled": True}}

    for bad in (True, "yes", 1, None, ["enabled"]):
        warns = config_store.validate_config({"hook_relay": bad})
        assert len(warns) == 1
        assert "'hook_relay'" in warns[0] and "expected dict" in warns[0]
        assert "hook_relay" not in config_store.usable({"hook_relay": bad})

    (gl_home / "config.json").write_text(json.dumps({"hook_relay": {"enabled": True}}), encoding="utf-8")
    p = subprocess.run(
        [sys.executable, str(Path(config_store.__file__).parents[1] / "diag.py"), "doctor", "--quick"],
        env={**os.environ, "GREENLIGHT_HOME": str(gl_home)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "unknown key 'hook_relay'" not in p.stderr
    checks = {c["check"]: c for c in json.loads(p.stdout)["checks"]}
    assert checks["config_schema"] == {"check": "config_schema", "ok": True, "n": 0}


def test_doctor_names_the_misspelled_setting_on_stderr_only(gl_home: Path) -> None:
    (gl_home / "config.json").write_text(json.dumps({"auto_merg": True}), encoding="utf-8")
    p = subprocess.run([sys.executable, str(Path(config_store.__file__).parents[1] / "diag.py"), "doctor", "--quick"],
                       env={**os.environ, "GREENLIGHT_HOME": str(gl_home)}, capture_output=True, text=True, check=False)
    assert "config.json: unknown key 'auto_merg'" in p.stderr
    assert "auto_merg" not in p.stdout and '"config_schema"' in p.stdout


def test_a_harness_entry_that_is_no_object_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    import harness

    monkeypatch.setitem(harness.CONFIG, "harnesses", {"codex": True})
    assert harness.conf("codex") == {} and harness.binary("codex")


def test_launching_an_agent_whose_harness_entry_is_no_object_says_so(gl_home: Path) -> None:
    (gl_home / "config.json").write_text(json.dumps({"harnesses": {"codex": "gpt-5"}}), encoding="utf-8")
    p = subprocess.run([sys.executable, str(Path(config_store.__file__).parents[1] / "greenlight.py"), "ade", "agent", "launch", "--agent", "codex",
                        "--worktree", f"path:{gl_home}", "--prompt", "hi"], stdin=subprocess.DEVNULL,
                       env={**os.environ, "GREENLIGHT_HOME": str(gl_home), "GREENLIGHT_TMUX_SOCKET": "gl-test-odd-harness"},
                       capture_output=True, text=True, check=False)
    assert p.returncode != 0 and "Traceback" not in p.stderr
    assert "harnesses must hold an object for each agent" in p.stderr


def test_an_odd_harness_entry_gives_no_model(monkeypatch: pytest.MonkeyPatch) -> None:
    import greenlight
    import harness_limits

    monkeypatch.setitem(greenlight.CONFIG, "harnesses", {"codex": "gpt-5"})
    assert greenlight.orca_agent(["--agent", "codex"]) == ["--agent", "codex"]
    assert harness_limits.effective_model("codex") is None


def test_diag_doctor_config_schema_check(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import diag

    (gl_home / "config.json").write_text(json.dumps({"merge_method": "squash"}), encoding="utf-8")
    res = diag.doctor(quick=True)
    checks = {c["check"]: c for c in res["checks"]}
    assert checks["config_schema"]["ok"] is True
    assert checks["config_schema"]["n"] == 0

    (gl_home / "config.json").write_text(
        json.dumps({"merge_method": "squash", "bogus_key": 1, "forge_concurrency": "bad"}),
        encoding="utf-8",
    )
    res2 = diag.doctor(quick=True)
    checks2 = {c["check"]: c for c in res2["checks"]}
    assert checks2["config_schema"].get("ok") is None
    assert checks2["config_schema"]["state"] == "warnings"
    assert checks2["config_schema"]["n"] == 2

    # Standalone diag.py resilience when _gl cannot be imported.
    real_import = builtins.__import__

    def _block_gl(name, *args, **kwargs):
        if name == "_gl" or name.startswith("_gl."):
            raise ImportError("blocked for standalone test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_gl)
    res3 = diag.doctor(quick=True)
    assert "config_schema" not in {c["check"] for c in res3["checks"]}


# ---- proc.py ----


def test_proc_classification_and_retry_wait() -> None:
    assert proc.classify_error(TimeoutError("deadline exceeded")) == "timeout"
    assert proc.classify_error("401 Unauthorized") == "auth"
    assert proc.classify_error("completely unknown") == "other"

    assert proc.scrub("GET https://gitlab.com/acme/rate-limiter !429 'login-service'") != ""
    assert proc.http_status("HTTP/2 429 Too Many Requests") == 429
    assert proc.http_status("no status") is None
    assert proc.is_rate_limited("HTTP 429 Too Many Requests")
    assert not proc.is_rate_limited("MR !429 in 'rate-limiter'")

    assert proc.forge_class("HTTP 401 Unauthorized") == "auth"
    assert proc.forge_class("HTTP 404 Not Found") == "not_found"
    assert proc.forge_class("HTTP 520 {message: 'cf'}") == "transient"
    assert proc.forge_class("HTTP 408 Request Timeout") == "timeout"
    assert proc.forge_class('HTTP 400 {"error":"invalid_grant"}') == "auth"
    assert proc.forge_class("HTTP 422 Unprocessable Entity") == "rejected"
    assert proc.forge_class("Could not resolve to a PullRequest") == "not_found"
    assert proc.forge_class("error connecting to api.github.com") == "network"
    assert proc.forge_class("API rate limit exceeded") == "rate_limit"
    assert proc.forge_class("Permission denied") == "permission"

    with mock.patch.object(proc.random, "uniform", return_value=0.0):
        assert proc.retry_wait(0) == 2.0
        assert proc.retry_wait(1) == 4.0
        assert proc.retry_wait(0, "Retry-After: 12", True) == 12.0
        assert proc.retry_wait(0, "Retry-After: 999", True) == proc.RATE_LIMIT_MAX_WAIT


def test_proc_forge_slot_and_busy(gl_home: Path) -> None:
    # Non-forge tool or cap=0 yields immediately without touching slot files.
    with proc.forge_slot("git"):
        pass
    with proc.forge_slot("glab", cap=0):
        pass

    slot_dir = gl_home / "forge_slots"
    slot_dir.mkdir(parents=True, exist_ok=True)
    fd = proc.try_slot(slot_dir, 1)
    assert fd is not None
    try:
        assert proc.try_slot(slot_dir, 1) is None
        with pytest.raises(proc.SlotBusy), proc.forge_slot("glab", wait=0.02, cap=1, slot_dir=slot_dir):
            pass
    finally:
        os.close(fd)


def test_proc_run_success_retries_and_errors(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    proc._backoff["spent"] = 0.0
    proc._slots["starved"] = False
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(gl_home / "no-glab-cfg"))
    for var in ("GITLAB_TOKEN", "GITLAB_ACCESS_TOKEN", "OAUTH_TOKEN"):
        monkeypatch.delenv(var, raising=False)

    # Success
    ok = subprocess.CompletedProcess(["echo", "hi"], 0, "hi\n", "")
    with mock.patch("subprocess.run", return_value=ok):
        assert proc.run(["echo", "hi"]) == "hi\n"

    # Transient failure retried and then succeeds
    bad503 = subprocess.CompletedProcess(["glab", "api", "x"], 1, "", "HTTP 503 Service Unavailable")
    with mock.patch("subprocess.run", side_effect=[bad503, ok]), mock.patch("time.sleep") as slept:
        d: dict = {}
        assert proc.run_with_retries(["glab", "api", "x"], tries=2, d=d) == "hi\n"
        assert d["tries"] == 2
        assert slept.called

    # Telemetry-contract error classes (no route to host, closed by remote, host key verification)
    assert proc.forge_class("connect: no route to host") == "network"
    assert proc.forge_class("closed by remote host") == "network"
    assert proc.forge_class("Host key verification failed.") == "auth"
    no_route = subprocess.CompletedProcess(["gh", "pr", "list"], 1, "", "connect: no route to host")
    with mock.patch("subprocess.run", side_effect=[no_route, ok]), mock.patch("time.sleep") as slept_net:
        d = {}
        assert proc.run_with_retries(["gh", "pr", "list"], tries=2, d=d) == "hi\n"
        assert d["tries"] == 2
        assert slept_net.called

    # 429 rate-limit retried even when tries=1, fails when budget exhausted
    bad429 = subprocess.CompletedProcess(["glab", "api", "x"], 1, "", "HTTP 429 Too Many Requests")
    proc._backoff["spent"] = proc.RATE_LIMIT_BUDGET
    with mock.patch("subprocess.run", return_value=bad429), mock.patch("time.sleep"):
        d = {}
        with pytest.raises(RuntimeError) as exc_info:
            proc.run_with_retries(["glab", "api", "x"], tries=1, d=d)
        assert exc_info.value._gl_class == "rate_limit"  # type: ignore[attr-defined]
        assert d["backoff_spent"] is True
    proc._backoff["spent"] = 0.0

    # TimeoutExpired retried and re-raised on exhaustion
    te = subprocess.TimeoutExpired(["git", "status"], 1)
    with mock.patch("subprocess.run", side_effect=[te, te]), mock.patch("time.sleep"):
        with pytest.raises(subprocess.TimeoutExpired) as te_info:
            proc.run_with_retries(["git", "status"], tries=2)
        assert te_info.value._gl_tool == "git"  # type: ignore[attr-defined]

    # FileNotFoundError on forge CLI -> msg_class == "missing"; gone cwd -> "other"
    with mock.patch("subprocess.run", side_effect=FileNotFoundError(2, "No such file")):
        with pytest.raises(RuntimeError) as fnf:
            proc.run_with_retries(["gh", "pr", "list"])
        assert fnf.value._gl_class == "missing"  # type: ignore[attr-defined]

        with pytest.raises(RuntimeError) as gone:
            proc.run_with_retries(["gh", "pr", "list"], cwd=gl_home / "deleted-dir")
        assert gone.value._gl_class == "other"  # type: ignore[attr-defined]

    # SlotBusy retries up to SLOT_BUSY_TRIES then sets starved and raises busy
    def _always_busy(*_a, **_kw):
        raise proc.SlotBusy("busy")

    with mock.patch.object(proc, "forge_slot", side_effect=_always_busy):
        d = {}
        with pytest.raises(RuntimeError) as busy_exc:
            proc.run_with_retries(["glab", "api", "x"], d=d)
        assert busy_exc.value._gl_class == "busy"  # type: ignore[attr-defined]
        assert d["slot_busy"] == proc.SLOT_BUSY_TRIES
        assert proc._slots["starved"] is True
    proc._slots["starved"] = False


def test_settings_writers_preserve_disjoint_updates_and_raw_sections(gl_home):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    import autonomy
    import decide
    import fullsend

    path = gl_home / "config.json"
    raw = {"other": 42, "system_one": "jev", "full_send": {"extra": True}, "orchestrator": {"keep": 1},
           "delivery": {"Audit Blocked": "banner", "other": "desk"}}
    path.write_text(json.dumps(raw))
    assert config_store.config(path=path)["other"] == 42  # prime stat_cached_json before writes

    barrier = threading.Barrier(4)

    def run_synced(fn, *args, **kwargs):
        barrier.wait(timeout=5)
        return fn(*args, **kwargs)

    with ThreadPoolExecutor(max_workers=4) as pool:
        confidence = pool.submit(run_synced, fullsend.set_min_confidence, 0.8)
        model = pool.submit(run_synced, fullsend.set_conf, effort="high")
        provider = pool.submit(run_synced, decide.set_conf, fallback="haiku")
        delivery = pool.submit(run_synced, autonomy.set_delivery, [("audit-blocked", "board")])
        assert confidence.result()["min_confidence"] == 0.8
        assert model.result() == fullsend.conf()
        assert provider.result() == decide.conf()
        assert delivery.result() == {"other": "desk", "audit-blocked": "board"}
    raw["orchestrator"]["min_confidence"] = 0.8
    raw["full_send"]["effort"] = "high"
    raw["system_one"] = {"provider": "jev", "fallback": "haiku"}
    raw["delivery"] = delivery.result()
    assert path.read_text() == json.dumps(raw, indent=2) + "\n"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    cached = config_store.config(path=path)
    assert cached["orchestrator"]["min_confidence"] == 0.8
    assert cached["full_send"]["effort"] == "high"
    assert cached["system_one"] == {"provider": "jev", "fallback": "haiku"}
    assert cached["delivery"] == delivery.result()


def test_decide_returns_its_own_commit_without_rereading(gl_home, monkeypatch):
    import decide

    path = gl_home / "config.json"
    path.write_text('{"system_one":{"provider":"jev","fallback":"haiku"}}')
    update = config_store.update

    def followed_by_another_writer(edit, *, path, **kwargs):
        committed = update(edit, path=path, **kwargs)
        assert json.loads(path.read_text()) == {"system_one": {"provider": "jev"}}
        update({"system_one": {"provider": "local"}}, path=path)
        return committed

    monkeypatch.setattr(config_store, "update", followed_by_another_writer)
    saved = decide.set_conf(fallback=None)
    assert saved["provider"] == "jev" and saved["fallback"] is None
    assert decide.conf()["provider"] == "local"


def test_fullsend_returns_its_own_commit_without_rereading(gl_home, monkeypatch):
    import fullsend

    path = gl_home / "config.json"
    path.write_text('{"full_send":{"effort":"medium","extra":true}}')
    update = config_store.update

    def followed_by_another_writer(edit, *, path, **kwargs):
        committed = update(edit, path=path, **kwargs)
        assert json.loads(path.read_text()) == {"full_send": {"effort": "high", "extra": True}}
        update({"full_send": {"effort": "low"}}, path=path)
        return committed

    monkeypatch.setattr(config_store, "update", followed_by_another_writer)
    saved = fullsend.set_conf(effort="high")
    assert saved["effort"] == "high"
    assert fullsend.conf()["effort"] == "low"


def test_settings_replace_failure_leaves_no_scratch_file(gl_home):
    import fullsend

    path = gl_home / "config.json"
    path.write_text("{}")
    with mock.patch.object(os, "replace", side_effect=OSError("failed")), pytest.raises(OSError):
        fullsend.set_min_confidence(0.5)
    assert path.read_text() == "{}"
    assert {p.name for p in gl_home.iterdir()} <= {"config.json", "config.lock"}


def test_settings_preserve_read_errors(gl_home):
    import autonomy
    import decide
    import fullsend

    path = gl_home / "config.json"
    setters = (
        decide.set_conf,
        fullsend.set_conf,
        lambda: fullsend.set_min_confidence(0.5),
        lambda: autonomy.set_delivery([("watch", "desk")]),
    )
    path.write_text("{broken")
    for setter in setters:
        with pytest.raises(json.JSONDecodeError):
            setter()
        with mock.patch.object(Path, "read_text", side_effect=PermissionError), pytest.raises(PermissionError):
            setter()
    assert path.read_text() == "{broken"

    path.write_text("[]")
    for setter in setters:
        with pytest.raises(ValueError, match="expected a JSON object"):
            setter()
    assert path.read_text() == "[]"


def test_settings_preserve_inaccessible_symlink_target(gl_home):
    import autonomy
    import decide
    import fullsend

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root bypasses chmod 000 directory permissions")
    hidden = gl_home / "hidden"
    hidden.mkdir()
    target = hidden / "config.json"
    target.write_text('{"keep": 1}\n', encoding="utf-8")
    path = gl_home / "config.json"
    path.symlink_to(target)
    hidden.chmod(0o000)
    try:
        for setter in (
            lambda: fullsend.set_conf(effort="high"),
            lambda: fullsend.set_min_confidence(0.8),
            lambda: decide.set_conf(fallback="haiku"),
            lambda: autonomy.set_delivery([("watch", "desk")]),
        ):
            with pytest.raises(PermissionError):
                setter()
        with pytest.raises(ValueError, match="invalid"):
            config_store.update({"name": "x"})
        assert path.is_symlink()
        assert os.readlink(path) == str(target)
        assert not list(gl_home.glob(".config.json.*"))
    finally:
        hidden.chmod(0o700)
    assert json.loads(path.read_text(encoding="utf-8")) == {"keep": 1}
