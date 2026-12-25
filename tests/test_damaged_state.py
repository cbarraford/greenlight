"""A damaged state file (torn, a list where an object goes, a wrong-typed entry) reads as empty and never stops a tick."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import adopt  # noqa: E402
import autonomy  # noqa: E402
import blocking  # noqa: E402
import campaigns  # noqa: E402
import chief_perms  # noqa: E402
import ci_intel  # noqa: E402
import decisions  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
import guardrails  # noqa: E402
import lifestage  # noqa: E402
import orchestrate  # noqa: E402
import prompt_store  # noqa: E402
import stacks  # noqa: E402
import trust  # noqa: E402
import ws_state  # noqa: E402
from _gl import config_store  # noqa: E402
from gl_core import forge  # noqa: E402

ODD = ["[1]", "{", '"x"', "5", "null"]


@pytest.mark.parametrize("text", ODD)
def test_every_loader_reads_a_damaged_file_as_empty(gl_home: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    monkeypatch.setattr(blocking, "REPOS", ["acme/widgets"])
    for name in ("watchdog", "campaigns", "stacks", "blocks", "pinged", "automations", "goal_backfill", "ci_intel", "last", "x"):
        (gl_home / f"{name}.json").write_text(text)
    assert guardrails._load_watch() == {}
    assert campaigns.load() == {"campaigns": []} and stacks.load() == {"edges": {}}
    assert blocking.cached() is None and lifestage.blocks() == {}
    assert greenlight.pinged() == {} and greenlight.backfills_load() == {}
    assert adopt.load(gl_home / "x.json", {}) == {} and adopt.interval_s() == 1800
    assert ci_intel.load() == ci_intel.blank()
    with pytest.raises(SystemExit, match="no scan yet"):
        orchestrate.scanned()


def test_a_save_over_a_damaged_file_keeps_a_copy_of_what_it_held(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """What only the user can give again: campaigns, always-allow rules, approved playbooks, signoffs, prompts' agents."""
    monkeypatch.setattr(greenlight, "STATE", gl_home)
    (gl_home / "prompts" / "widgets").mkdir(parents=True)

    def signoff(stage: str) -> None:
        monkeypatch.setattr(sys, "argv", ["greenlight.py", "signoff", "acme/widgets", "7", stage])
        greenlight.main()

    saves = {
        "campaigns.json": lambda n: campaigns.update(lambda d: d["campaigns"].append({"id": n, "members": []})),
        "chat-allow.json": lambda n: chief_perms.add_always([f"Bash({n}:*)"]),
        "trusted_playbooks.json": lambda n: trust._save({n: {"sha": n}}),
        "signoffs.json": signoff,
        "prompts/widgets/agents.json": lambda n: prompt_store._set_prompt_agent("widgets", n, '{"model": "claude-opus-5-5"}'),
    }
    for name, save in saves.items():
        f = gl_home / name
        save("one")
        whole = f.read_text()
        save("two")
        assert not list(f.parent.glob(f"{f.name}.unreadable-*")), name  # a good file leaves nothing behind
        f.write_text(whole[:-3])
        save("three")
        assert [c.read_text() for c in f.parent.glob(f"{f.name}.unreadable-*")] == [whole[:-3]], name
        assert "three" in f.read_text(), name


def test_a_wrong_typed_entry_is_left_out_and_the_rest_kept(gl_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(blocking, "REPOS", ["acme/widgets"])

    def put(name: str, body: object) -> None:
        (gl_home / f"{name}.json").write_text(json.dumps(body))

    good = {"since": 1}
    put("watchdog", {"a": good, "b": 5})
    put("campaigns", {"campaigns": [good, 5]})
    put("stacks", {"edges": {"a": good, "b": 5}})
    put("goal_backfill", {"a": good, "b": 5})
    put("automations", {"greenlight": 5})
    put("ci_intel", {**ci_intel.blank(), "jobs": 5})
    assert guardrails._load_watch() == {"a": good}
    assert campaigns.load()["campaigns"] == [good] and stacks.load()["edges"] == {"a": good}
    assert greenlight.backfills_load() == {"a": good} and adopt.interval_s() == 1800
    assert ci_intel.load() == ci_intel.blank()
    assert adopt._dict(good) == good and adopt._dict([1]) == {}
    put("blocks", {"ts": time.time(), "blocks": {"a": good}})
    assert blocking.cached() == lifestage.blocks() == {"a": good}


def test_a_card_with_a_word_where_a_list_goes_still_reads() -> None:
    blank = ws_state.blank("dark-mode")
    lists = [k for k, v in blank.items() if isinstance(v, list | dict)]
    card = ws_state._decode_card("dark-mode", (json.dumps({**{k: "x" for k in lists}, "goal": "Add dark mode"}),))
    assert lists and all(card[k] == blank[k] for k in lists) and card["goal"] == "Add dark mode"


def test_a_half_empty_decision_is_skipped_and_a_whole_one_left_as_written(gl_home: Path) -> None:
    whole = {"id": "q1", "ts": 5, "workspace": "w", "key": "k", "question": "Q?", "answer": None, "closed": None, "via": "ping", "kind": "x"}
    lines = [whole, {}, {"key": "k2"}, {"id": "q2", "ts": "soon", "via": None}]
    f = gl_home / "decisions.jsonl"
    f.write_text("".join(json.dumps(r) + "\n" for r in lines))
    got, raw = decisions._load_uncached_with_raw(f)
    assert [r["id"] for r in got] == ["q1", "", "q2"]
    assert all(r["ts"] == -1 and r["question"] == r["via"] == "" for r in got[1:])
    assert json.dumps(got[0]) == raw[0]  # or book() would rewrite the whole journal on each save


def test_autonomy_log_and_forge_cache_count_past_odd_entries(gl_home: Path) -> None:
    (gl_home / "autonomy.jsonl").write_text('[1]\n{"kind": "merge"}\n5\n')
    assert autonomy.audit_log() == [{"kind": "merge"}]
    assert forge._count("many") == 0 and forge._count([1]) == 0 and forge._count(7) == 7


@pytest.mark.parametrize(("val", "want"), [
    (3, 3), (3.0, 3), ("3", 3), (" 4 ", 4), (0, 0), (-1, None), (1.5, None), ("lots", None), (True, None), (None, None),
    ([1], None), (float("nan"), None), (float("inf"), None),
])
def test_a_cap_is_a_whole_number(val: object, want: int | None) -> None:
    assert config_store.whole(val) == want


def test_a_mistyped_cap_falls_back_to_the_default_and_doctor_says_so() -> None:
    raw = {"max_dispatch": "lots", "max_concurrent_agents": "4", "skip": ["merge"]}
    assert config_store.orchestrator_opts(raw) == {"max_concurrent_agents": 4, "skip": ["merge"]}
    assert config_store.orchestrator_opts("on") == {}
    assert config_store.validate_config({"orchestrator": raw}) == [
        "key 'orchestrator': 'max_dispatch' must be a whole number of 0 or more, so it's ignored"]


def test_doctor_counts_damaged_files_and_names_them_on_stderr_only(gl_home: Path) -> None:
    (gl_home / "goals.json").write_text("{")
    (gl_home / "last.json").write_text("{}")
    assert [f.name for f in diag._torn_state()] == ["goals.json"]
    p = subprocess.run([sys.executable, str(SCRIPTS / "diag.py"), "doctor", "--quick"], capture_output=True, text=True, check=False)
    check = next(c for c in json.loads(p.stdout)["checks"] if c["check"] == "state_files")
    assert check["ok"] is False and check["n"] == 1
    assert "goals.json" in p.stderr and "goals.json" not in p.stdout


@pytest.mark.parametrize("text", ["{", None])
def test_the_board_before_a_first_scan_says_so(gl_home: Path, text: str | None) -> None:
    if text:
        (gl_home / "last.json").write_text(text)
    for args in (["board"], ["board", "--quick"]):
        p = subprocess.run([sys.executable, str(SCRIPTS / "dash.py"), *args], capture_output=True, text=True, check=False)
        assert p.returncode == 1 and "no scan yet" in p.stderr and "Traceback" not in p.stderr


def test_a_card_whose_last_situation_is_no_json_is_refreshed(gl_home: Path) -> None:
    (gl_home / "state").mkdir(exist_ok=True)
    ws_state.path("dark-mode").write_text(json.dumps({"schema": 1, "situation_source": "not json"}))
    ws_state.observe({"id": "w1", "name": "dark-mode", "goal": "Add dark mode", "branch": "dark-mode", "next": {"step": "ci_green"}, "mr": None})
    assert json.loads(ws_state.load("dark-mode")["situation_source"])[0] == "ci_green"


def test_a_damaged_cache_entry_is_a_miss_and_a_whole_one_a_hit(gl_home: Path) -> None:
    mr = {"iid": 1}
    whole = {"fp": "f", "at": time.time(), "mr": mr}
    rows = {"gitlab:p#1": whole, "gitlab:p#2": {**whole, "at": "soon"}, "gitlab:p#3": {"fp": "f", "at": time.time()}, "gitlab:p#4": [1]}
    (gl_home / "mr_cache.json").write_text(json.dumps({"scans": "x", "mrs": rows}))
    cache = greenlight.MrCache(ttl=600, every=0)
    assert [cache.get("gitlab", "p", n, "f") for n in (1, 2, 3, 4, 5)] == [mr, None, None, None, None]


@pytest.mark.parametrize("raw", [True, [1], "on"])
def test_wrong_typed_ci_settings_mean_the_defaults(gl_home: Path, raw: object) -> None:
    (gl_home / "config.json").write_text(json.dumps({"ci_intel": raw}))
    assert ci_intel.opts() == {**ci_intel.DEFAULTS, "retry_cap": 1, "min_branches": 2}
