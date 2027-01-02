"""Desktop Projects on the host (projects.py): validation, persistence, CLI, and phone-safe group resolution."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("GREENLIGHT_HOME", tempfile.mkdtemp(prefix="gl-projects-test-"))
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import projects  # noqa: E402


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(projects, "_CACHE", (None, []))
    return tmp_path


def test_clean_validates_schema_and_rejects_bad_entries():
    good = [
        {"id": "p1", "name": "Commerce", "repos": ["shop", "billing"], "dirs": ["/srv/commerce"], "dir": "/srv/commerce"},
        {"id": "p_docs", "name": "Docs", "repos": ["acme/docs"], "dirs": []},
        {
            "id": "p_posix",
            "name": "Alice's R&D",
            "repos": ["rd"],
            "dirs": [
                "/srv/Alice's Projects/R&D",
                "/srv/proj[1]/v1..v2",
                "/srv/Cafe\u0301/mark\u20dd/join\u200c\u200d",
            ],
            "dir": "/srv/Alice's Projects/R&D",
        },
    ]
    assert projects.clean(good) == good

    for bad in (
        "not-a-list",
        [{"id": "bad", "name": "No p prefix", "repos": [], "dirs": []}],
        [{"id": "p1", "name": "x" * 81, "repos": [], "dirs": []}],
        [{"id": "p1", "name": "Bad dir", "repos": [], "dirs": ["relative/path"]}],
        [{"id": "p1", "name": "Traversal", "repos": [], "dirs": ["/srv/../etc"]}],
        [{"id": "p1", "name": "Trailing traversal", "repos": [], "dirs": ["/srv/.."]}],
        [{"id": "p1", "name": "Root traversal", "repos": [], "dirs": ["/.."]}],
        [{"id": "p1", "name": "Bad default dir", "repos": [], "dirs": [], "dir": "/srv/../etc"}],
        [{"id": "p1", "name": "Shell metachar", "repos": [], "dirs": ["/srv/a;b"]}],
        [{"id": "p1", "name": "Bad repos", "repos": [123], "dirs": []}],
        [{"id": "p1", "name": "Too many repos", "repos": [f"r{i}" for i in range(501)], "dirs": []}],
    ):
        with pytest.raises(ValueError):
            projects.clean(bad)


def test_save_load_and_cli_round_trip(home):
    assert projects.load() == []
    sample = [{"id": "p1", "name": "Commerce", "repos": ["shop", "billing"], "dirs": ["/srv/commerce"]}]
    assert projects.save(sample) == sample
    assert projects.load() == sample
    assert (home / "projects.json").stat().st_mode & 0o777 == 0o600

    # CLI show and set (via stdin and argv)
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    shown = subprocess.run([sys.executable, str(ROOT / "scripts" / "projects.py"), "show"], capture_output=True, text=True, env=env, check=True)
    assert json.loads(shown.stdout) == sample

    updated = [{"id": "p2", "name": "Core", "repos": ["api", "web"], "dirs": []}]
    pushed = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set"],
        input=json.dumps(updated), capture_output=True, text=True, env=env, check=True,
    )
    assert json.loads(pushed.stdout) == updated
    assert projects.load() == updated

    bad = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set"],
        input=json.dumps([{"id": "bad", "name": "X", "repos": [], "dirs": []}]), capture_output=True, text=True, env=env, check=False,
    )
    assert bad.returncode == 2
    assert projects.load() == updated  # failed write leaves previous file intact


def test_load_skips_malformed_entries_and_handles_corrupt_json(home):
    (home / "projects.json").write_text("{not valid", encoding="utf-8")
    assert projects.load() == []

    mixed = [
        {"id": "p1", "name": "Good", "repos": ["shop"], "dirs": []},
        {"id": "bad", "name": "Skip me", "repos": [], "dirs": []},
    ]
    (home / "projects.json").write_text(json.dumps(mixed), encoding="utf-8")
    assert projects.load() == [mixed[0]]


def test_phone_groups_resolves_multi_repo_dirs_and_checked_in_config_without_leaking_paths(home, tmp_path):
    # Repo with checked-in .greenlight/config.json naming its project
    gl_repo = tmp_path / "gl-checkout"
    (gl_repo / ".greenlight").mkdir(parents=True)
    (gl_repo / ".greenlight" / "config.json").write_text(json.dumps({"name": "Greenlight"}), encoding="utf-8")

    # Repo whose .greenlight.json names a project, but projects.json overrides it into Commerce
    overridden = tmp_path / "shop-checkout"
    overridden.mkdir()
    (overridden / ".greenlight.json").write_text(json.dumps({"name": "OtherName"}), encoding="utf-8")

    # Repo with "No Man's Land" name in .greenlight.json should be ignored
    nml_repo = tmp_path / "nml-checkout"
    nml_repo.mkdir()
    (nml_repo / ".greenlight.json").write_text(json.dumps({"name": "No Man's Land"}), encoding="utf-8")

    saved = [
        {"id": "p1", "name": "Commerce", "repos": ["shop-local", "billing"], "dirs": ["/srv/commerce"]},
        {"id": "p2", "name": "Ops", "repos": ["orgB/api"], "dirs": []},
    ]
    projects.save(saved)

    snap = {
        "trees": [
            {"project": "shop-local", "path": str(overridden), "main": True},
            {"project": "greenlight", "path": str(gl_repo), "main": True},
            {"project": "nml", "path": str(nml_repo), "main": True},
            {"project": "checkout-dir", "path": "/srv/commerce/checkout-dir", "main": True},
        ],
        "pucks": [
            {"name": "w1", "project": "acme/shop", "repo": "shop-local", "path": "/work/w1"},
            {"name": "w2", "project": "acme/billing", "repo": "billing", "path": "/work/w2"},
            {"name": "w3", "project": "acme/checkout-dir", "repo": "checkout-dir", "path": "/work/w3"},
            {"name": "w4", "project": "cbarraford/greenlight", "repo": "greenlight", "path": "/work/w4"},
            {"name": "w5", "project": "orgB/api", "repo": "api", "path": "/work/w5"},
            {"name": "w6", "project": "acme/unassigned", "repo": "unassigned", "path": "/work/w6"},
        ],
        "merged": [
            {"name": "m1", "project": "acme/billing", "repo": "billing", "path": "/work/m1"},
        ],
    }

    groups = projects.phone_groups(snap)
    by_name = {g["name"]: g for g in groups}
    assert set(by_name) == {"Commerce", "Ops", "Greenlight"}
    assert "dirs" not in by_name["Commerce"] and "dir" not in by_name["Commerce"]
    assert "/srv/commerce" not in json.dumps(groups)
    assert set(by_name["Commerce"]["repos"]) == {"acme/billing", "acme/checkout-dir", "acme/shop", "billing", "checkout-dir", "shop-local"}
    assert set(by_name["Greenlight"]["repos"]) == {"cbarraford/greenlight", "greenlight"}
    assert set(by_name["Ops"]["repos"]) == {"orgB/api"}


def test_phone_groups_exact_org_repo_beats_bare_name_and_prevents_poisoning(home):
    saved = [
        {"id": "p1", "name": "Alpha", "repos": ["api"], "dirs": []},
        {"id": "p2", "name": "Beta", "repos": ["orgB/api"], "dirs": []},
        {"id": "p3", "name": "alpha", "repos": ["extra"], "dirs": []},
    ]
    snap = {
        "pucks": [
            {"name": "a", "project": "orgA/api", "repo": "api", "path": "/w/a"},
            {"name": "b", "project": "orgB/api", "repo": "api", "path": "/w/b"},
        ],
    }
    groups = projects.phone_groups(snap, saved=saved)
    assert [g["name"] for g in groups] == ["Alpha", "Beta"]
    by_name = {g["name"]: g for g in groups}
    assert set(by_name["Alpha"]["repos"]) == {"api", "extra", "orgA/api"}
    assert set(by_name["Beta"]["repos"]) == {"orgB/api"}

    # Qualified org/repo match never adds bare repo name to poison another org's repo
    saved_only_qualified = [{"id": "p2", "name": "Ops", "repos": ["orgB/api"], "dirs": []}]
    groups2 = projects.phone_groups(snap, saved=saved_only_qualified)
    assert groups2 == [{"id": "p2", "name": "Ops", "repos": ["orgB/api"]}]


def test_phone_groups_path_only_worktree_does_not_pull_whole_repo(home):
    saved = [{"id": "p1", "name": "Scratch", "repos": [], "dirs": ["/srv/scratch"]}]
    snap = {
        "trees": [{"project": "infra", "path": "/srv/infra", "main": True}],
        "pucks": [
            {"name": "infra-fix", "project": "acme/infra", "repo": "infra", "path": "/srv/scratch/infra-fix"},
            {"name": "infra-other", "project": "acme/infra", "repo": "infra", "path": "/srv/wt/infra-other"},
        ],
    }
    groups = projects.phone_groups(snap, saved=saved)
    assert groups == [{"id": "p1", "name": "Scratch", "repos": []}]


def test_mac_validation_parity_timestamp_ordering_cache_and_recursion(home, monkeypatch, capsys):
    # Decomposed Unicode accent (APFS NFD), missing name, and 20 family emoji match Swift's rules
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466"
    mac_ok = [
        {"id": "p1", "name": family * 20, "repos": ["shop"], "dirs": ["/srv/Cafe\u0301"]},
        {"id": "p2", "repos": [], "dirs": []},
    ]
    cleaned = projects.clean(mac_ok)
    assert cleaned[0]["dirs"] == ["/srv/Cafe\u0301"] and cleaned[1]["name"] == ""

    # Timestamp ordering: newer edit wins, older/equal edit is ignored, future clock is clamped
    newer = [{"id": "p1", "name": "Commerce", "repos": ["shop"], "dirs": []}]
    older = [{"id": "p1", "name": "Commerc", "repos": ["shop"], "dirs": []}]
    assert projects.save(newer, at=2000.0, now=1500.0) == newer  # clamped to 1500.0
    assert projects.save(older, at=1400.0, now=1600.0) == newer  # stale write rejected
    assert projects.load() == newer
    assert projects.main(["set", "--at", "1700.0", json.dumps(older)]) == 0
    assert json.loads(capsys.readouterr().out) == older
    assert projects.load() == older

    # Transient read OSError does not poison cache for unchanged stat
    f = home / "projects.json"
    projects._CACHE = (None, [])
    orig_read = Path.read_text
    calls = {"n": 0}

    def flaky_read(self, *args, **kwargs):
        if self == f and calls["n"] == 0:
            calls["n"] += 1
            raise PermissionError("transient")
        return orig_read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read)
    assert projects.load() == []
    assert projects.load() == older

    # Deeply nested JSON (RecursionError) never crashes load() or CLI set
    deep = "[" * 2000 + "]" * 2000
    f.write_text(deep, encoding="utf-8")
    assert projects.load() == []
    assert projects.main(["set", deep]) == 2


def test_project_for_path_matches_project_dirs(home):
    projects.save([{"id": "p1", "name": "Commerce", "repos": [], "dirs": ["/srv/commerce"]}])
    assert projects.project_for_path("/srv/commerce/scratch") == "Commerce"
    assert projects.project_for_path("/srv/commerce") == "Commerce"
    assert projects.project_for_path("/srv/commerce-other/x") == ""
    assert projects.project_for_path("") == ""


def test_main_cli_in_process_branches(home, capsys):
    sample = [{"id": "p1", "name": "Commerce", "repos": ["shop"], "dirs": []}]
    assert projects.main(["set", json.dumps(sample)]) == 0
    assert json.loads(capsys.readouterr().out) == sample
    assert projects.main(["show"]) == 0
    assert json.loads(capsys.readouterr().out) == sample
    assert projects.main(["--help"]) == 0
    assert projects.main(["bogus"]) == 2
    assert projects.main(["set", "{bad"]) == 2

    # Invalid UTF-8 bytes in projects.json must not crash load()
    projects.projects_file().write_bytes(b"\xff\xfe\x00\x80")
    assert projects.load() == []

    # Unreadable existing projects.json (PermissionError) must abort save() instead of bypassing stale-write protection
    projects.save([{"id": "p1", "name": "Keep", "repos": ["shop"], "dirs": []}], at=500.0, now=600.0)
    orig_read = projects.Path.read_text

    def _deny(self: Path, *args: object, **kwargs: object) -> str:
        if self == projects.projects_file():
            raise PermissionError("denied")
        return orig_read(self, *args, **kwargs)  # type: ignore[arg-type]

    with mock.patch.object(projects.Path, "read_text", _deny):
        try:
            projects.save([{"id": "p1", "name": "Stale", "repos": ["shop"], "dirs": []}], at=100.0, now=600.0)
        except PermissionError:
            pass
        else:
            raise AssertionError("expected PermissionError to abort save()")
    assert projects.load()[0]["name"] == "Keep"

    # Grapheme-aware phone_groups preserves multi-codepoint emoji names (and flags/keycaps) intact
    family20 = "\U0001f468\u200d\U0001f469\u200d\U0001f467\u200d\U0001f466" * 20
    flags41 = "\U0001f1fa\U0001f1f8" * 41
    projects.save([
        {"id": "p1", "name": family20, "repos": ["shop"], "dirs": []},
        {"id": "p2", "name": flags41, "repos": ["docs"], "dirs": []},
    ], at=700.0, now=800.0)
    groups = projects.phone_groups()
    assert [g["name"] for g in groups] == [family20, flags41]


def test_korean_nfd_cli_save_preserves_and_propagates_all_groups(home):
    import unicodedata

    ko_nfc = "결제 및 주문 관리 서비스와 고객 지원 시스템 통합 프로젝트 개발 환경 설정 및 운영 자동화"
    ko_nfd = unicodedata.normalize("NFD", ko_nfc)
    assert len(ko_nfc) == 51 and len(ko_nfd) > 80
    assert projects._grapheme_len(ko_nfd) == 51

    # Reproduces the verifier defect: saving an NFD Korean name via CLI --at 200 after NFC --at 100
    # must succeed and update unrelated groups too.
    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    old_payload = [
        {"id": "p1", "name": ko_nfc, "repos": ["shop", "billing"], "dirs": []},
        {"id": "p2", "name": "Old", "repos": ["docs"], "dirs": []},
    ]
    new_payload = [
        {"id": "p1", "name": ko_nfd, "repos": ["shop", "billing"], "dirs": []},
        {"id": "p2", "name": "New", "repos": ["docs"], "dirs": []},
    ]
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set", "--at", "100"],
        input=json.dumps(old_payload), capture_output=True, text=True, env=env, check=True,
    )
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set", "--at", "200"],
        input=json.dumps(new_payload), capture_output=True, text=True, env=env, check=False,
    )
    assert res.returncode == 0, res.stderr
    loaded = projects.load()
    assert loaded[0]["name"] == ko_nfd and loaded[1]["name"] == "New"
    assert [g["name"] for g in projects.phone_groups()] == [ko_nfd, "New"]


def test_grapheme_limits_and_uax29_rules():
    import unicodedata

    # Boundary: 80 NFD Hangul syllables (240 code points) pass; 81 fail
    syl_nfd = unicodedata.normalize("NFD", "결")  # L + V + T (3 code points)
    assert len(syl_nfd) == 3
    assert projects.clean([{"id": "p1", "name": syl_nfd * 80, "repos": [], "dirs": []}])[0]["name"] == syl_nfd * 80
    with pytest.raises(ValueError):
        projects.clean([{"id": "p1", "name": syl_nfd * 81, "repos": [], "dirs": []}])

    # Hangul LV+T, LVT+T, extended Jamo, subdivision flag tags, emoji ZWJ, CR+LF, and Control breaks
    england = "\U0001f3f4\U000e0067\U000e0062\U000e0065\U000e006e\U000e0067\U000e007f"
    assert projects._grapheme_len("가\u11af") == 1  # LV + T
    assert projects._grapheme_len("각\u11af") == 1  # LVT + T
    assert projects._grapheme_len("\ua960\ud7b0\ud7cb") == 1  # Extended L + V + T
    assert projects._grapheme_len(england) == 1
    assert projects._grapheme_len(england * 80) == 80
    assert projects._grapheme_len("\U0001f3f3\ufe0f\u200d\U0001f308") == 1  # rainbow flag
    assert projects._grapheme_len("\u2764\ufe0f\u200d\U0001f525") == 1  # heart on fire
    assert projects._grapheme_len("\U0001f642\u200d\u2194\ufe0f") == 1  # head shaking horizontally
    assert projects._grapheme_len("\r\n") == 1
    assert projects._grapheme_len("\n\r") == 2
    assert projects._grapheme_len("\n\u0301") == 2

    # GB11: ZWJ only joins Extended_Pictographic sequences (and SpacingMark breaks GB11), never Latin/Hangul/non-pictographic
    assert projects._grapheme_len("a" * 79 + "\u00a9\u200d\u00a9") == 80  # © is Extended_Pictographic
    assert projects._grapheme_len("a" * 79 + "\u2318\u200d\u2318") == 81  # ⌘ is not Extended_Pictographic
    assert projects._grapheme_len("a" * 79 + "\U0001f600\u093e\u200d\U0001f600") == 81  # SpacingMark breaks GB11
    assert projects._grapheme_len("a\u200d" * 80 + "b") == 81
    assert projects._grapheme_len("가\u200d" * 80 + "가") == 81
    assert projects._grapheme_len((syl_nfd + "\u200d") * 80 + syl_nfd) == 81
    for bad_zwj in (
        "a" * 79 + "\u2318\u200d\u2318",
        "a" * 79 + "\U0001f600\u093e\u200d\U0001f600",
        "a\u200d" * 80 + "b",
        "가\u200d" * 80 + "가",
        (syl_nfd + "\u200d") * 80 + syl_nfd,
    ):
        with pytest.raises(ValueError):
            projects.clean([{"id": "p1", "name": bad_zwj, "repos": [], "dirs": []}])

    # GB9c: Indic conjuncts (Consonant + Virama (+ ZWJ) + Consonant) stay one grapheme cluster; ZWNJ breaks GB9c
    assert projects._grapheme_len("a" * 79 + "\u0915\u094d\u0937") == 80  # क्ष
    assert projects._grapheme_len("a" * 79 + "\u0915\u094d\u200d\u0937") == 80  # क्‍ष
    assert projects._grapheme_len("a" * 79 + "\u0915\u094d\u200c\u0937") == 81  # ZWNJ breaks GB9c
    assert projects._grapheme_len("a" * 79 + "\U0001f600\u09be\u200d\U0001f600") == 80  # Mc Extend preserves GB11
    assert projects._grapheme_len("a" * 79 + "\u0e01\u0e33") == 80  # Thai SpacingMark กำ
    assert projects.clean([{"id": "p1", "name": "a" * 79 + "\u0915\u094d\u200d\u0937", "repos": [], "dirs": []}])
    assert projects.clean([{"id": "p1", "name": "a" * 79 + "\u0e01\u0e33", "repos": [], "dirs": []}])
    with pytest.raises(ValueError):
        projects.clean([{"id": "p1", "name": "a" * 79 + "\u0915\u094d\u200c\u0937", "repos": [], "dirs": []}])


def test_truncate_graphemes_and_repo_config_preserve_clusters(home, tmp_path):
    import unicodedata

    syl_nfd = unicodedata.normalize("NFD", "결")
    assert projects._truncate_graphemes(syl_nfd * 85) == syl_nfd * 80
    assert projects._truncate_graphemes("가\u200d" * 85) == "가\u200d" * 80
    assert projects._truncate_graphemes("a" + "\u0301" * (projects.MAX_NAME_CODEPOINTS + 10)) == ""

    repo_dir = tmp_path / "ko-repo"
    repo_dir.mkdir()
    (repo_dir / ".greenlight.json").write_text(json.dumps({"name": syl_nfd * 85}), encoding="utf-8")
    groups = projects.phone_groups({"trees": [{"project": "ko", "path": str(repo_dir), "main": True}]}, saved=[])
    assert groups == [{"id": "pproject", "name": syl_nfd * 80, "repos": ["ko"]}]


def test_unicode_prepend_batch_sync_and_checked_in_truncation(home, tmp_path):
    # UAX #29 GB9b: Unicode Prepend (e.g. U+0600 ARABIC NUMBER SIGN) joins with the following char, matching Swift String.count.
    name_80 = "A" * 79 + "\u0600\u0661"
    name_81 = "A" * 80 + "\u0600\u0661"
    assert projects._grapheme_len(name_80) == 80
    assert projects._grapheme_len(name_81) == 81
    assert projects._grapheme_len("\u0600\u0601\u0661") == 1
    assert projects._grapheme_len("\u0600\n") == 2
    assert projects._grapheme_len("\u0600\u200b") == 2  # Cf Control breaks after Prepend
    assert projects._grapheme_len("\u0600\U0001f1fa\U0001f1f8") == 1  # Prepend + RI + RI
    assert projects._grapheme_len("A" * 79 + "\U00011a3a\U00011a0b") == 80  # U+11A3A Zanabazar Square Prepend
    assert projects._grapheme_len("A" * 80 + "\U00011a3a\U00011a0b") == 81
    assert projects._truncate_graphemes(name_81) == "A" * 80  # does not split \u0600\u0661 cluster

    env = {**os.environ, "GREENLIGHT_HOME": str(home)}
    initial = [
        {"id": "p1", "name": "A" * 78 + "\u0600\u0661", "repos": ["shop", "billing"], "dirs": []},
        {"id": "p2", "name": "Ops2", "repos": ["db"], "dirs": []},
    ]
    updated = [
        {"id": "p1", "name": name_80, "repos": ["shop", "billing"], "dirs": []},
        {"id": "p2", "name": "Ops3", "repos": ["db"], "dirs": []},
    ]
    subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set", "--at", "50"],
        input=json.dumps(initial), capture_output=True, text=True, env=env, check=True,
    )
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "projects.py"), "set", "--at", "100"],
        input=json.dumps(updated), capture_output=True, text=True, env=env, check=False,
    )
    assert res.returncode == 0, res.stderr
    loaded = projects.load()
    assert loaded[0]["name"] == name_80 and loaded[1]["name"] == "Ops3"

    with pytest.raises(ValueError):
        projects.clean([{"id": "p1", "name": name_81, "repos": [], "dirs": []}])

    # Checked-in .greenlight.json name exceeding 80 clusters with Prepend truncates cleanly without splitting the cluster.
    repo_dir = tmp_path / "prepend-repo"
    repo_dir.mkdir()
    (repo_dir / ".greenlight.json").write_text(json.dumps({"name": "A" * 79 + "\u0600\u0661" + "Z" * 5}), encoding="utf-8")
    groups = projects.phone_groups({"trees": [{"project": "ar", "path": str(repo_dir), "main": True}]}, saved=[])
    assert groups == [{"id": "p" + "a" * 40, "name": name_80, "repos": ["ar"]}]
