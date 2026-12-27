"""Away hours on the host (away.py): what's kept, whose edit wins, and what they hold."""
from __future__ import annotations

import datetime as dt
import json
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

import pytest

import away
import greenlight

NIGHT = {"enabled": True, "start": 1320, "end": 420, "tz": "Europe/Berlin", "interrupt": ["agent-stuck"], "at": 1000}


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    return tmp_path


def at(h, m=0, tz="Europe/Berlin"):
    return dt.datetime(2026, 12, 1, h, m, tzinfo=ZoneInfo(tz)).timestamp()


def test_the_newest_edit_wins_and_the_rest_of_config_stays(home):
    (home / "config.json").write_text(json.dumps({"phone": {"enabled": True}}))
    assert away.load()["at"] == 0
    assert away.save(NIGHT, now=5000) == NIGHT
    assert away.save(NIGHT | {"at": 900, "enabled": False}, now=5000) == NIGHT  # made earlier, sent later
    assert away.save(NIGHT | {"at": 9000, "end": 480}, now=5000)["at"] == 5000  # a clock that runs ahead
    assert away.save(NIGHT | {"at": 6000, "end": 300}, now=7000)["end"] == 300
    assert json.loads((home / "config.json").read_text())["phone"] == {"enabled": True}
    lines = [json.loads(x) for x in (home / "outbox.jsonl").read_text().splitlines()]
    assert [x["away"]["end"] for x in lines] == [420, 480, 300]  # one line for each edit that stood


def test_the_same_hours_again_are_kept_but_are_no_news(home):
    """A Mac whose clock runs ahead answers each outbox line with its edit: that must end, not go round until the clocks meet."""
    for now in (5000, 5001, 5002):
        assert away.save(NIGHT | {"at": 5060}, now=now)["at"] == now
    assert len((home / "outbox.jsonl").read_text().splitlines()) == 1


@pytest.mark.parametrize("at", ["yesterday", [1], 9e15, True])
def test_a_broken_time_in_the_config_gives_way_to_an_edit(home, at):
    (home / "config.json").write_text(json.dumps({"away": NIGHT | {"at": at}}))
    assert away.save(NIGHT | {"end": 300}, now=5000) == NIGHT | {"end": 300} == away.load()


def test_two_devices_at_once_leave_the_newest():
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda n: away.save(NIGHT | {"at": n, "start": n}), range(1, 25)))
    assert away.load()["start"] == 24


@pytest.mark.parametrize("bad", [
    None, [], {}, NIGHT | {"enabled": 1}, NIGHT | {"start": 1440}, NIGHT | {"end": -1}, NIGHT | {"start": True}, NIGHT | {"start": 1.5},
    NIGHT | {"tz": "Mars/Base"}, NIGHT | {"tz": "../../etc/passwd"}, NIGHT | {"tz": 3}, NIGHT | {"interrupt": "all"},
    NIGHT | {"interrupt": ["x"] * 41}, NIGHT | {"at": "now"}, NIGHT | {"at": -1}, NIGHT | {"at": float("nan")}])
def test_bad_hours_are_refused_and_nothing_is_written(home, bad):
    with pytest.raises(ValueError):
        away.save(bad)
    assert not (home / "config.json").exists()


def test_a_broken_hand_edit_falls_back_to_the_defaults(home):
    (home / "config.json").write_text(json.dumps({"away": {"start": "late"}}))
    assert away.load() == away.DEFAULT


@pytest.mark.parametrize(("hour", "minute", "held"), [(21, 59, False), (22, 0, True), (23, 30, True), (3, 0, True), (6, 59, True), (7, 0, False)])
def test_hours_past_midnight(hour, minute, held):
    assert away.holds("merge-held", at(hour, minute), NIGHT) is held


def test_what_is_never_held():
    assert not away.holds("agent-stuck", at(23), NIGHT)
    assert not away.holds("merge-held", at(23), NIGHT | {"enabled": False})
    assert not away.holds("merge-held", at(23), NIGHT | {"end": 1320})
    assert away.holds("merge-held", at(4), NIGHT | {"start": 180, "end": 480}) and not away.holds("merge-held", at(8), NIGHT | {"start": 180, "end": 480})
    assert not away.holds("merge-held", at(17, tz="America/New_York") - 7 * 3600, NIGHT)  # its own time zone, not the host's


def test_the_command(capsys):
    assert away.main(["set", json.dumps(NIGHT)]) == 0
    assert json.loads(capsys.readouterr().out) == NIGHT
    assert away.main(["show"]) == 0
    assert json.loads(capsys.readouterr().out) == NIGHT
    assert away.main(["set", "{"]) == 2
    assert away.main([]) == 2
