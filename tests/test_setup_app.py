"""The app's setup screen (app/Sources/Setup.swift) against the scripts it stands in for before they're installed."""
import base64
import io
import json
import os
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import bins  # noqa: E402

SWIFT = (ROOT / "app/Sources/Setup.swift").read_text()


def _extract_boot() -> str:
    m = re.search(r'static let boot = """\n(.*?)\n    """', SWIFT, re.S)
    assert m
    return re.sub(r"^    ", "", m.group(1), flags=re.M).replace("\\\\", "\\")


def _make_archive(version: str = "1.0.0", *, include_update: bool = True, broken_scan: str = "", update_override: str = "") -> bytes:
    """Build an in-memory release-shaped greenlight-backend tarball using the real scripts/update.py."""
    buf = io.BytesIO()
    prefix = f"greenlight-backend-{version}"
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        def add(rel: str, content: bytes) -> None:
            info = tarfile.TarInfo(f"{prefix}/{rel}")
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))

        add("VERSION", f"{version}\n".encode())
        add("SKILL.md", b"# greenlight\n")
        add("scripts/diag.py", (ROOT / "scripts/diag.py").read_bytes())
        add("scripts/greenlight.py", (broken_scan or "import sys\n").encode())
        if include_update:
            upd = update_override.encode() if update_override else (ROOT / "scripts/update.py").read_bytes()
            add("scripts/update.py", upd)
        # update.py's smoke test runs diag.py doctor --quick which imports _gl
        for p in sorted((ROOT / "scripts/_gl").glob("*.py")):
            add(f"scripts/_gl/{p.name}", p.read_bytes())
    return buf.getvalue()


def _run_boot(tmp_path: Path, payload: bytes, extra_env: dict[str, str] | None = None, *args: str) -> dict:
    env = os.environ | {
        "GREENLIGHT_HOME": str(tmp_path / "gl"),
        "GREENLIGHT_SKILL": str(tmp_path / "skill"),
        **(extra_env or {}),
    }
    p = subprocess.run(
        [sys.executable, "-I", "-c", _extract_boot(), *args],
        input=base64.b64encode(payload).decode(),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert p.returncode == 0, (p.stdout, p.stderr)
    return json.loads(p.stdout.strip().splitlines()[-1])


def test_setup_looks_where_the_scripts_look():
    m = re.search(r"static let dirs = \[(.*?)\]", SWIFT, re.S)
    assert m
    node = re.search(r"static let nodeDirs = \[(.*?)\]", SWIFT, re.S)
    assert node
    assert tuple(re.findall(r'"([^"]+)"', node.group(1))) == bins.NODE_DIRS
    assert tuple(re.findall(r'"([^"]+)"', m.group(1))) + bins.NODE_DIRS == bins.DIRS


def test_setup_min_versions_match_diag_doctor():
    import diag  # noqa: PLC0415

    m = re.search(r"static let minVersions\b.*?=\s*\[(.*?)\]", SWIFT, re.S)
    assert m, "Setup.swift must declare minVersions matching diag._OLDEST"
    found = {k: (int(a), int(b)) for k, a, b in re.findall(r'"([^"]+)"\s*:\s*\((\d+),\s*(\d+)\)', m.group(1))}
    expected = {("wt" if k == "worktrunk" else k): v for k, v in diag._OLDEST.items()}
    assert found == expected


def test_boot_is_python():
    compile(_extract_boot(), "boot", "exec")


def test_boot_bad_archive_and_missing_update_return_clean_json(tmp_path: Path):
    env = os.environ | {"GREENLIGHT_HOME": str(tmp_path / "gl"), "GREENLIGHT_SKILL": str(tmp_path / "skill")}
    p = subprocess.run(
        [sys.executable, "-I", "-c", _extract_boot()],
        input="not!!!valid-base64",
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert p.returncode == 0
    res = json.loads(p.stdout.strip().splitlines()[-1])
    assert res["ok"] is False and res["reason"] == "bad_archive"

    corrupt = _run_boot(tmp_path, b"not a tar.gz")
    assert corrupt["ok"] is False and corrupt["reason"] == "bad_archive"

    # Truncated valid gzip tarball raises EOFError/zlib.error during member extraction
    valid = _make_archive("1.0.0")
    truncated = _run_boot(tmp_path, valid[: len(valid) // 2])
    assert truncated["ok"] is False and truncated["reason"] == "bad_archive"

    missing = _run_boot(tmp_path, _make_archive(include_update=False))
    assert missing["ok"] is False and missing["reason"] == "bad_archive" and "update.py" in missing["detail"]


def test_boot_surfaces_update_status_crash_and_malformed_status(tmp_path: Path):
    res = _run_boot(tmp_path, _make_archive(update_override="import sys\nprint('boom', file=sys.stderr)\nsys.exit(1)\n"))
    assert res["ok"] is False and res["reason"] == "crashed" and "boom" in res["detail"]

    # A status response claiming {"ok": true} without a managed field must never be treated as installed
    bogus = _run_boot(tmp_path, _make_archive(update_override="print('{\"ok\": true}')\n"))
    assert bogus["ok"] is False and bogus["reason"] == "crashed" and "managed" in bogus["detail"]

    # Non-dict JSON and nonzero exit with {"ok": true} are both rejected as crashed
    non_dict = _run_boot(tmp_path, _make_archive(update_override="print('[]')\n"))
    assert non_dict["ok"] is False and non_dict["reason"] == "crashed"
    bad_rc = _run_boot(tmp_path, _make_archive(update_override="import sys\nprint('{\"ok\": true}')\nsys.exit(1)\n"))
    assert bad_rc["ok"] is False and bad_rc["reason"] == "crashed" and "exit 1" in bad_rc["detail"]

    # Install returning {"ok": true} without a valid string version is rejected as crashed
    no_ver = _run_boot(
        tmp_path,
        _make_archive(update_override="import json, sys\nprint(json.dumps({'managed': 'none'} if sys.argv[1] == 'status' else {'ok': True}))\n"),
    )
    assert no_ver["ok"] is False and no_ver["reason"] == "crashed" and "version" in no_ver["detail"]


def test_boot_limit_parsing_handles_invalid_and_excessive_values(monkeypatch):
    src = _extract_boot().split("def main(", 1)[0]
    ns: dict = {}
    exec(compile(src, "boot", "exec"), ns)  # noqa: S102 - static code from Setup.swift
    _limit = ns["_limit"]
    for raw in ("nan", "inf", "-inf", "-1", "0", "abc", ""):
        monkeypatch.setenv("GL_TEST_LIM", raw)
        assert _limit("GL_TEST_LIM", 30.0) == 30.0
    monkeypatch.setenv("GL_TEST_LIM", "999")
    assert _limit("GL_TEST_LIM", 30.0) == 30.0
    monkeypatch.setenv("GL_TEST_LIM", "0.3")
    assert _limit("GL_TEST_LIM", 30.0) == 0.3


def test_boot_timeouts_on_updater_and_post_swap_scan(tmp_path: Path):
    hung_status = _run_boot(
        tmp_path / "status_timeout",
        _make_archive(update_override="import time\ntime.sleep(10)\n"),
        extra_env={"GREENLIGHT_SETUP_TIMEOUT": "0.3"},
    )
    assert hung_status["ok"] is False and hung_status["reason"] == "timeout"

    # A hanging post-swap scan starts and is cut off before finishing without undoing the install
    started = tmp_path / "scan_started.txt"
    marker = tmp_path / "scan_finished.txt"
    hung_scan = _run_boot(
        tmp_path / "scan_timeout",
        _make_archive(
            "1.0.0",
            broken_scan=(
                f"import pathlib, time\npathlib.Path({str(started)!r}).write_text('go')\n"
                f"time.sleep(5)\npathlib.Path({str(marker)!r}).write_text('done')\n"
            ),
        ),
        extra_env={"GREENLIGHT_SETUP_SCAN_TIMEOUT": "0.3"},
    )
    assert started.exists() and not marker.exists()
    assert hung_scan["ok"] is True and hung_scan["current"] == "1.0.0"
    assert (tmp_path / "scan_timeout" / "skill" / "VERSION").read_text().strip() == "1.0.0"


def test_boot_leaves_existing_checkout_copy_and_unrelated_link_alone(tmp_path: Path):
    tar = _make_archive("1.0.0")
    for kind in ("git", "copy", "link"):
        root = tmp_path / kind
        skill = root / "skill"
        if kind == "link":
            target = root / "elsewhere"
            target.mkdir(parents=True)
            (target / "keep.txt").write_text("mine\n")
            skill.symlink_to(target)
        else:
            skill.mkdir(parents=True)
            (skill / "keep.txt").write_text("mine\n")
            if kind == "git":
                (skill / ".git").mkdir()
        res = _run_boot(root, tar)
        assert res["ok"] is False and res["reason"] == "managed" and res["detail"] == kind
        if kind == "link":
            assert os.readlink(skill) == str(root / "elsewhere")
            assert (root / "elsewhere" / "keep.txt").read_text() == "mine\n"
        else:
            assert not skill.is_symlink() and (skill / "keep.txt").read_text() == "mine\n"


def test_boot_fresh_install_refuses_active_versions_and_recovers_interrupted(tmp_path: Path):
    # 1. Fresh install succeeds even when the post-swap scan fails
    r1 = _run_boot(tmp_path, _make_archive("1.0.0", broken_scan="import sys; sys.exit(1)\n"))
    assert r1["ok"] is True and r1["current"] == "1.0.0"
    skill = tmp_path / "skill"
    assert skill.is_symlink() and (skill / "VERSION").read_text().strip() == "1.0.0"

    # 2. A second boot while 1.0.0 is active refuses to overwrite/downgrade it
    r2 = _run_boot(tmp_path, _make_archive("0.9.0"))
    assert r2["ok"] is False and r2["reason"] == "already_installed" and r2["detail"] == "1.0.0"
    assert (skill / "VERSION").read_text().strip() == "1.0.0"

    # 3. Interrupted first swap (skill -> code/current dangling, no active version) recovers cleanly
    (tmp_path / "gl" / "code" / "current").unlink()
    assert skill.is_symlink() and not skill.exists()
    r3 = _run_boot(tmp_path, _make_archive("1.1.0"))
    assert r3["ok"] is True and r3["current"] == "1.1.0"
    assert (skill / "VERSION").read_text().strip() == "1.1.0"


def test_boot_update_replaces_an_active_install_but_nothing_else(tmp_path: Path):
    assert _run_boot(tmp_path, _make_archive("1.0.0"))["ok"] is True
    skill, scanned = tmp_path / "skill", tmp_path / "scanned"
    scan = f"import pathlib\npathlib.Path({str(scanned)!r}).write_text('')\n"
    r = _run_boot(tmp_path, _make_archive("1.1.0", broken_scan=scan), None, "update")
    assert r["ok"] is True and r["previous"] == "1.0.0" and not scanned.exists()
    assert (skill / "VERSION").read_text().strip() == "1.1.0"

    theirs = tmp_path / "copy" / "skill"
    theirs.mkdir(parents=True)
    (theirs / "keep.txt").write_text("mine\n")
    r = _run_boot(tmp_path / "copy", _make_archive("1.1.0"), None, "update")
    assert r["ok"] is False and r["reason"] == "managed" and [p.name for p in theirs.iterdir()] == ["keep.txt"]
