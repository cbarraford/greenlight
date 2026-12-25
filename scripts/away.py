#!/usr/bin/env python3
"""Away hours: when Greenlight holds what would interrupt you. Kept on the host, so the Mac app and a paired phone share them.

  away.py show          this host's hours as JSON
  away.py set <JSON>    {"enabled", "start", "end" (minutes after midnight), "tz" (IANA), "interrupt" [kinds], "at"}; prints what stands

config.json `away` holds them. Every device keeps a copy and the newest edit wins: `at` is when it was made, so a device that was offline
with an old copy can't undo a later change. `at` 0: nobody has set them here, and the Mac app's defaults apply."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import sys
import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import decisions  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
from _gl import config_store  # noqa: E402
from _gl.telemetry_gen import AWAY_DEFAULT_INTERRUPT  # noqa: E402

DAY = 1440
DEFAULT: dict[str, Any] = {"enabled": True, "start": 180, "end": 480, "tz": "", "interrupt": list(AWAY_DEFAULT_INTERRUPT), "at": 0}
MAX_KINDS = 40


def clean(raw: Any) -> dict[str, Any]:
    """Checked hours, or ValueError saying what's wrong. The rest of a partial edit isn't guessed: every field is sent every time."""
    if not isinstance(raw, dict):
        raise ValueError("away hours must be a JSON object")
    on, tz, kinds, at = raw.get("enabled"), raw.get("tz"), raw.get("interrupt"), raw.get("at")
    if not isinstance(on, bool):
        raise ValueError("enabled must be true or false")
    for f in ("start", "end"):
        if type(raw.get(f)) is not int or not 0 <= raw[f] < DAY:
            raise ValueError(f"{f} must be minutes after midnight, 0 to {DAY - 1}")
    if not isinstance(kinds, list) or len(kinds) > MAX_KINDS or not all(isinstance(k, str) and len(k) <= 60 for k in kinds):
        raise ValueError("interrupt must be a list of question kinds")
    if isinstance(at, bool) or not isinstance(at, int | float) or not 0 <= at < 1e11:
        raise ValueError("at must be the time of the edit, in seconds")
    try:
        if not isinstance(tz, str) or (tz and not ZoneInfo(tz)):
            raise ValueError
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("tz must be an IANA time zone, such as Europe/Berlin") from None
    return {"enabled": on, "start": raw["start"], "end": raw["end"], "tz": tz, "interrupt": sorted({s for k in kinds if (s := decisions.slug(k))}), "at": at}


def _kept(section: Any) -> dict[str, Any]:
    with contextlib.suppress(ValueError):  # a hand edit that doesn't check out: the defaults, not a night of banners
        return clean({**DEFAULT, **section}) if isinstance(section, dict) else dict(DEFAULT)
    return dict(DEFAULT)


def load() -> dict[str, Any]:
    return _kept(config_store.get_section("away"))


def save(new: Any, now: float | None = None) -> dict[str, Any]:
    """Keep `new` if it's a later edit than what's here. Returns what stands. The outbox tells an open Mac app of new hours; a later
    `at` alone is kept quietly, or a Mac whose clock runs ahead would send its edit again at every echo."""
    hours = clean(new)
    hours["at"] = min(hours["at"], time.time() if now is None else now)  # a clock that runs ahead must not win for ever
    news = False

    def edit(cfg: dict[str, Any]) -> dict[str, Any]:
        nonlocal news
        was = _kept(cfg.get("away"))
        if hours["at"] <= was["at"]:
            return cfg
        news = was["at"] == 0 or hours | {"at": 0} != was | {"at": 0}
        return cfg | {"away": hours}
    config_store.update(edit)
    if news:
        greenlight.outbox({"away": hours})
    return load()


def holds(kind: str, now: float | None = None, hours: dict[str, Any] | None = None) -> bool:
    """Whether a question of this kind waits until away hours end. Equal start and end hold nothing, as in the app."""
    h = load() if hours is None else hours
    if not h["enabled"] or h["start"] == h["end"] or kind in h["interrupt"]:
        return False
    t = dt.datetime.fromtimestamp(time.time() if now is None else now, ZoneInfo(h["tz"]) if h["tz"] else None)
    m = t.hour * 60 + t.minute
    return h["start"] <= m < h["end"] if h["start"] < h["end"] else m >= h["start"] or m < h["end"]


def main(argv: list[str]) -> int:
    if argv == ["show"]:
        print(json.dumps(load()))
        return 0
    if len(argv) == 2 and argv[0] == "set":
        try:
            print(json.dumps(save(json.loads(argv[1]))))
        except (ValueError, OSError) as e:
            print(f"away: {e}", file=sys.stderr)
            return 2
        return 0
    print(__doc__, file=sys.stderr)
    return 0 if argv in (["-h"], ["--help"]) else 2


if __name__ == "__main__":
    diag.install("away")
    sys.exit(main(sys.argv[1:]))
