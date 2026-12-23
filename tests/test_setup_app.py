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


def _make_archive(version: str = "1.0.0", *, include_update: bool = True, broken_scan: str = "", crash_status: bool = False) -> bytes:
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
            upd = (ROOT / "scripts/update.py").read_bytes()
            if crash_status:
                upd = b"import sys\nprint('boom', file=sys.stderr)\nsys.exit(1)\n"
            add("scripts/update.py", upd)
        # update.py's smoke test runs diag.py doctor --quick which imports _gl
        for p in sorted((ROOT / "scripts/_gl").glob("*.py")):
            add(f"scripts/_gl/{p.name}", p.read_bytes())
    return buf.getvalue()


def _run_boot(tmp_path: Path, payload: bytes) -> dict:
    env = os.environ | {
        "GREENLIGHT_HOME": str(tmp_path / "gl"),
        "GREENLIGHT_SKILL": str(tmp_path / "skill"),
    }
    p = subprocess.run(
        [sys.executable, "-I", "-c", _extract_boot()],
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
    assert tuple(re.findall(r'"([^"]+)"', m.group(1))) == bins.DIRS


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

    missing = _run_boot(tmp_path, _make_archive(include_update=False))
    assert missing["ok"] is False and missing["reason"] == "bad_archive" and "update.py" in missing["detail"]


def test_boot_surfaces_update_status_crash(tmp_path: Path):
    res = _run_boot(tmp_path, _make_archive(crash_status=True))
    assert res["ok"] is False and res["reason"] == "crashed" and "boom" in res["detail"]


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
