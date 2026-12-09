"""Unit tests for scripts/_gl/state_io.py (atomic writes, locking, PID-verified slot locks)."""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _gl import state_io  # noqa: E402


def test_atomic_write_and_read_json(tmp_path):
    p = tmp_path / "sub" / "data.json"
    assert state_io.read_json(p, {"default": 1}) == {"default": 1}
    state_io.write_json_atomic(p, {"a": 1, "b": "ok"}, indent=2, mode=0o600, trailing_newline=True)
    assert p.read_text().endswith("\n")
    assert state_io.read_json(p) == {"a": 1, "b": "ok"}
    assert (p.stat().st_mode & 0o777) == 0o600
    assert list(p.parent.glob("*.tmp")) == []


def test_read_json_corrupt_returns_default(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{not json")
    assert state_io.read_json(p, []) == []


def test_file_lock_non_truncating_and_nonblock(tmp_path):
    lock_file = tmp_path / "state.lock"
    lock_file.write_text("keep-me")
    with state_io.file_lock(lock_file):
        assert lock_file.read_text() == "keep-me"


def test_acquire_slot_writes_atomic_meta_and_verifies_pid_on_release(tmp_path):
    lock_dir = tmp_path / "locks"
    with state_io.acquire_slot(lock_dir, max_slots=1, wait_secs=2, label="unit") as held:
        meta = json.loads((held / "meta.json").read_text())
        assert meta["pid"] == os.getpid()
        assert meta["label"] == "unit"
    assert not held.exists()

    # Simulate another process stealing/reclaiming the slot before our finally runs:
    # release_slot_if_owned MUST NOT delete a slot now owned by a different PID.
    with state_io.acquire_slot(lock_dir, max_slots=1, wait_secs=2, label="stolen") as held2:
        state_io.write_json_atomic(held2 / "meta.json", {"pid": os.getpid() + 999999, "ts": 1, "label": "other"})
    assert held2.exists(), "slot owned by another PID must not be deleted on release"


def test_reclaim_slot_if_dead(tmp_path):
    slot = tmp_path / "slot-1.lock"
    slot.mkdir()
    state_io.write_json_atomic(slot / "meta.json", {"pid": 999999999, "ts": 1})
    assert state_io.reclaim_slot_if_dead(slot) is True
    assert not slot.exists()
