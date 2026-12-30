"""Desktop Projects on the host (projects.py): validation, persistence, CLI, and phone-safe group resolution."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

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
    ]
    assert projects.clean(good) == good

    for bad in (
        "not-a-list",
        [{"id": "bad", "name": "No p prefix", "repos": [], "dirs": []}],
        [{"id": "p1", "name": "x" * 81, "repos": [], "dirs": []}],
        [{"id": "p1", "name": "Bad dir", "repos": [], "dirs": ["relative/path"]}],
        [{"id": "p1", "name": "Traversal", "repos": [], "dirs": ["/srv/../etc"]}],
        [{"id": "p1", "name": "Bad default dir", "repos": [], "dirs": [], "dir": "/srv/../etc"}],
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
    assert set(by_name["Ops"]["repos"]) == {"api", "orgB/api"}


def test_phone_groups_exact_org_repo_beats_bare_name_and_dedupes_case_insensitively(home):
    saved = [
        {"id": "p1", "name": "Alpha", "repos": ["api"], "dirs": []},
        {"id": "p2", "name": "Beta", "repos": ["orgB/api"], "dirs": []},
        {"id": "p3", "name": "alpha", "repos": ["extra"], "dirs": []},
    ]
    snap = {
        "pucks": [
            {"name": "a", "project": "orgA/api", "repo": "", "path": "/w/a"},
            {"name": "b", "project": "orgB/api", "repo": "", "path": "/w/b"},
        ],
    }
    groups = projects.phone_groups(snap, saved=saved)
    assert [g["name"] for g in groups] == ["Alpha", "Beta"]
    by_name = {g["name"]: g for g in groups}
    assert set(by_name["Alpha"]["repos"]) == {"api", "extra", "orgA/api"}
    assert set(by_name["Beta"]["repos"]) == {"orgB/api"}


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
