"""An agent out of quota leaves the rotation by itself until its reset: the scan records the limit its screen shows, every
pick skips a capped agent, a dispatch that died on quota doesn't count against the stall guard, and with every agent
capped the workspace waits without asking anyone."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
if __name__ != "__main__":
    import pytest
    pytest.skip("standalone test script; CI runs it in its own process", allow_module_level=True)
import os, tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_MEMORY=tempfile.mkdtemp())  # never the real ~/.greenlight
os.environ.pop("GREENLIGHT_USAGE", None)
import json, pathlib, time
from unittest import mock
import ade_common, greenlight, harness, harness_limits, orchestrate, ws_state

HOME = pathlib.Path(os.environ["GREENLIGHT_HOME"])
greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]
orchestrate.harness.unavailable = lambda name: None  # simulated launches, independent of local logins
orchestrate.current_mr_state = orchestrate.scanned_mr_state
orchestrate.branch_has_open_mr = lambda r: False
# agy's own screen on 2026-12-10, as Orca's terminal read returns it
AGY_SCREEN = ["> Fix CI (pipeline failed)", "", "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. "
              "Resets in 58h32m9s.", "", "> ", "  ? for shortcuts"]


def reset():
    for f in ("provider-limits.json", "usage.json"):
        (HOME / f).unlink(missing_ok=True)
    harness_limits.clear_caches()


def usage(**caps):
    """usage.json with each named provider's one window full until `caps[name]` (an epoch)."""
    now = time.time()
    (HOME / "usage.json").write_text(json.dumps({"p": {n: {"at": now, "windows": [{"label": "Week", "pct": 100.0, "resets": until}]}
                                                       for n, until in caps.items()}}))
    harness_limits.clear_caches()


def row(name, action="Fix CI (pipeline failed)", agent=None, nxt=None):
    r = {"id": f"id-{name}", "name": name, "path": "/nonexistent", "branch": name, "project": "octo/app", "forge": "github",
         "goal": f"Merge #1: {name}", "comment": "", "linked_mr": 1, "agent": agent or {"state": "none", "type": None, "last": ""},
         "next": {"step": "ci_green", "owner": "agent", "action": action, **(nxt or {})}, "life": {"at": "2.1"},
         "mr": {"iid": 1, "ref": "#1", "web_url": "https://example.test/pr/1", "title": name, "state": "opened", "role": "author",
                "sha": "abc", "pipeline": "failed", "failed_jobs": [], "conflicts": False, "threads": 0, "todo_threads": [],
                "source_branch": name, "target_branch": "main"}}
    return orchestrate.keyed([r])[0]


# ---- the screen: agy's "Individual quota reached" is a usage limit, and its countdown is the reset
seen = ade_common.agent_state(AGY_SCREEN, "agy")
assert seen["state"] == "rate_limited" and seen["prob"] >= greenlight.SURE, seen
assert abs(harness_limits.parse_reset_in(AGY_SCREEN[2], 1000.0) - (1000 + 58 * 3600 + 32 * 60 + 9)) < 1
assert harness_limits.parse_reset_in("Try again in 2 days 3 hours", 0) == 51 * 3600
assert harness_limits.parse_reset_in("resets in 45 minutes", 0) == 45 * 60
assert harness_limits.parse_reset_in("5-hour limit reached ∙ resets 3pm", 0) is None  # a clock time: usage.json or the 5 min default
assert harness_limits.parse_reset_in("resets in 400 days", 0) == harness_limits.MAX_KNOWN_RESET
assert harness_limits.parse_reset_in("Your quota will reset after 2h30m.", 0) == 2.5 * 3600

# ---- the scan records what it saw, and hands off to an agent with quota
reset()
printed = time.time() - 2 * 3600  # the line came out two hours before this scan
terms = {"w": [{"handle": "term-1", "agentIdentity": "antigravity", "tabId": "t", "leafId": "l", "lastOutputAt": int(printed * 1000)}]}
with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": AGY_SCREEN}}):
    w = {"id": "w", "next": {"owner": "agent", "action": "Fix CI"}, "agent": {"state": "done", "type": "agy", "pane_key": "t:l", "last": ""}}
    greenlight.agent_overlay(w, terms)
assert w["next"]["agent"] == "claude" and "[agy out of tokens: dispatch with claude]" in w["next"]["action"], w["next"]
until = harness_limits.cap_until("agy")
want = printed + 58 * 3600 + 32 * 60 + 9  # the screen's 58h from when it was printed: not the 1 h cap, not from the scan
assert until and abs(until - want) < 2, (until, want)
for _ in range(3):  # the same screen on later scans: the reset stays put
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": AGY_SCREEN}}):
        greenlight.agent_overlay({"id": "w", "next": {"owner": "agent", "action": "Fix CI"},
                                  "agent": {"state": "done", "type": "agy", "pane_key": "t:l", "last": ""}}, terms)
assert abs(harness_limits.cap_until("agy") - want) < 2
greenlight.note_limit("antigravity", ["⚠ Individual quota reached. Resets in 1h."])  # no output time: the recorded limit is kept
assert abs(harness_limits.cap_until("agy") - want) < 2
greenlight.note_limit("codex", ["try again in 3 days", "", "You've hit your usage limit.", "› "], int(time.time() * 1000))
assert harness_limits.cap_until("codex") - time.time() < harness_limits.MAX_COOLDOWN + 5  # the old "3 days" above the limit line isn't its reset
harness_limits.clear_limit("codex")
# round 2: a screen with no countdown, read long after it was printed, never shortens a live limit another path recorded
harness_limits.record_limit("claude", "", now=time.time())  # e.g. chat's fallback: 5 min from now
live = harness_limits.cap_until("claude")
greenlight.note_limit("claude", ["5-hour limit reached ∙ resets 3pm", "> "], int((time.time() - 1200) * 1000))
assert harness_limits.cap_until("claude") == live, (harness_limits.cap_until("claude"), live)
harness_limits.clear_limit("claude")
# round 2: no output time (herdr, a quiet Basement pane): once its reset passes, the same old screen isn't a fresh limit
t0 = time.time()
first = harness_limits.note_screen_limit("pi", AGY_SCREEN[2], now=t0)
assert abs(first - (t0 + 58 * 3600 + 32 * 60 + 9)) < 2
after = first + 60
assert harness_limits.note_screen_limit("pi", AGY_SCREEN[2], now=after) == first  # the same screen: still the old limit
assert harness_limits.recorded_until("pi", after) is None and harness_limits.cap_until("pi", now=after) is None
second = harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 2h.", now=after)  # a new hit: recorded
assert abs(second - (after + 7200)) < 2
# round 3: a redraw moves the pane's output time, not the reset
redrawn = harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 2h.", printed=after + 9000, now=after + 9000)
assert redrawn == second and harness_limits.cap_until("pi", now=after + 9000) is None, (redrawn, second)
# a successful call clears it; the old screen still on the pane doesn't put it back
harness_limits.note_screen_limit("pi", AGY_SCREEN[2], now=after)
harness_limits.clear_limit("pi")
assert harness_limits.note_screen_limit("pi", AGY_SCREEN[2], printed=after - 10, now=after) == 0.0 and not harness.is_capped("pi")
harness_limits.clear_limit("pi")
# a resized pane rewraps the same message and redraws: neither moves its reset, before or after it passes
t0 = time.time()
wide = "⚠ Individual quota reached. Please upgrade your subscription. Resets in 58h32m9s."
armed = harness_limits.note_screen_limit("pi", wide, now=t0, pane="w1")
for narrow in ("⚠ Individual quota reached. Please\nupgrade your subscription. Resets in 58h32m9s.",
               "⚠ Individual quota reached.\nPlease upgrade your subscription. Resets\nin 58h32m9s.\n> draft"):
    for at in (t0 + 7200, armed + 60):
        assert harness_limits.note_screen_limit("pi", narrow, printed=at, now=at, pane="w1") == armed, (narrow, at)
assert harness_limits.note_screen_limit("pi", wide, now=armed + 60, pane="w2") > armed  # another pane's is a new limit
harness_limits.clear_limit("pi")
# round 4: two panes showing agy's limit, read with no output time: each is recorded once, nothing re-arms after the reset
t1 = time.time()
a = harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 58h32m9s.", now=t1, pane="p1")
b = harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 40h1m0s.", now=t1 + 60, pane="p2")
assert b == a  # never shortened
for k in range(1, 4):  # 70 h steps: both screens still on their panes
    harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 58h32m9s.", now=t1 + 70 * 3600 * k, pane="p1")
    harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 40h1m0s.\n> half-typed draft", now=t1 + 70 * 3600 * k, pane="p2")
    assert harness_limits.cap_until("pi", now=t1 + 70 * 3600 * k) is None
harness_limits.clear_limit("pi")
harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 58h32m9s.", now=t1 + 300 * 3600, pane="p1")
assert harness_limits.cap_until("pi", now=t1 + 300 * 3600) is None  # cleared by a success: the old screen doesn't re-arm it
harness_limits.record_limit("pi", "", now=t1 + 301 * 3600)  # another path's record keeps the screens it saw
harness_limits.clear_limit("pi")
harness_limits.note_screen_limit("pi", "⚠ Individual quota reached. Resets in 40h1m0s.", now=t1 + 302 * 3600, pane="p2")
assert harness_limits.cap_until("pi", now=t1 + 302 * 3600) is None
harness_limits.clear_limit("pi")
# round 4: no reset known and the same text on a new pane (a fresh dispatch ran out again): recorded, backing off
t2 = time.time()
first = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", now=t2, pane="n1")
assert abs(first - (t2 + harness_limits.LIMIT_COOLDOWN)) < 1
again = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", now=first + 10, pane="n2")
assert abs(again - (first + 10 + 2 * harness_limits.LIMIT_COOLDOWN)) < 1, (again, first)
third = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", now=again + 10, pane="n3")
assert abs(third - (again + 10 + 4 * harness_limits.LIMIT_COOLDOWN)) < 1
two_panes = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", now=again + 20, pane="n4")
assert two_panes - third < 30 and json.loads((HOME / "provider-limits.json").read_text())["opencode"]["streak"] == 2  # same live limit: no extra step
# round 6: a headless failure (chat, auto) with no countdown keeps the backoff step and never shortens a longer limit
harness_limits.record_limit("opencode", "You've hit your usage limit.", now=again + 30)
rec = json.loads((HOME / "provider-limits.json").read_text())["opencode"]
assert rec["streak"] == 2 and rec["until"] >= int(two_panes) and rec["seen"], rec
harness_limits.clear_limit("opencode")
t3 = time.time()
long_ = harness_limits.note_screen_limit("opencode", "⚠ Individual quota reached. Resets in 50h.", now=t3, pane="L")
assert harness_limits.record_limit("opencode", "usage limit reached", now=t3 + 60) == long_  # not cut to 5 min
harness_limits.clear_limit("opencode")
# round 6: a pane printed while the limit was live, read after it lapsed, is the same episode (judged at print time)
t4 = time.time()
lim = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", printed=t4, now=t4, pane="a")
late = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", printed=t4 + 100, now=t4 + 400, pane="b")
assert json.loads((HOME / "provider-limits.json").read_text())["opencode"]["streak"] == 0 and late <= t4 + 401, (lim, late)
harness_limits.clear_limit("opencode")
# round 7: the agent's own countdown corrects a wrong long limit; a corrupt record is ignored, not trusted forever
t5 = time.time()
harness_limits.note_screen_limit("opencode", "⚠ Individual quota reached. Resets in 190h.", printed=t5, now=t5, pane="w")
assert harness_limits.record_limit("opencode", "You've hit your usage limit · try again in 20m", now=t5 + 60) == t5 + 60 + 1200
harness_limits.clear_limit("opencode")
for bad in ({"until": 1.7e15, "streak": "x"}, {"until": "soon", "streak": -4}, {"until": True, "streak": 99}):
    (HOME / "provider-limits.json").write_text(json.dumps(json.loads((HOME / "provider-limits.json").read_text()) | {"opencode": bad}))
    harness_limits.clear_caches()
    got = harness_limits.note_screen_limit("opencode", "You've hit your usage limit.", now=t5, pane=str(bad))
    assert t5 + 299 <= got <= t5 + harness_limits.MAX_COOLDOWN + 1, (bad, got - t5)
    assert harness_limits.record_limit("opencode", "You've hit your usage limit.", now=t5) <= t5 + harness_limits.MAX_COOLDOWN + 1
harness_limits.clear_limit("opencode")
# round 7: a screen the reader calls rate_limited with no limit line: the countdown in its unrelated text isn't parsed
assert harness_limits.limit_tail("build notes: try again in 9 days\n> ") == ""
assert harness_limits.note_screen_limit("opencode", "build notes: try again in 9 days\n> ", now=t5, pane="q") <= t5 + harness_limits.LIMIT_COOLDOWN + 1
harness_limits.clear_limit("opencode")
# round 8: agy's pools (Gemini, Claude models) are one record: a shorter pane's countdown never cuts a longer one
t6 = time.time()
long_ = harness_limits.note_screen_limit("opencode", "⚠ Individual quota reached. Resets in 100h.", printed=t6, now=t6, pane="claude-pool")
assert harness_limits.note_screen_limit("opencode", "⚠ Individual quota reached. Resets in 2h.", printed=t6, now=t6, pane="gemini-pool") == long_
harness_limits.clear_limit("opencode")
# round 8: a stored end past 8 days out (a ms epoch, corrupt) holds nothing
(HOME / "provider-limits.json").write_text(json.dumps(json.loads((HOME / "provider-limits.json").read_text()) | {"opencode": {"until": 1.7e15}}))
harness_limits.clear_caches()
assert harness_limits.recorded_until("opencode") is None and harness.is_capped("opencode") is None and harness_limits.cap_until("opencode") is None
harness_limits.clear_limit("opencode")
# round 9: the user's way out of a long screen limit (agy's Claude pool out, its Gemini one free): harness.py limits --clear
import subprocess
harness_limits.note_screen_limit("opencode", "⚠ Individual quota reached. Resets in 100h.", pane="cli")
cli = [sys.executable, str(pathlib.Path(harness.__file__)), "limits", "--clear", "opencode"]
out = subprocess.run(cli, capture_output=True, text=True, env={**os.environ, "GREENLIGHT_USAGE": "off"}, check=True)
harness_limits.clear_caches()
got = json.loads(out.stdout)
assert got["harness"] == "opencode" and got["cleared"] and not got["capped"] and "note" not in got, got
assert harness_limits.recorded_until("opencode") is None
usage(opencode=time.time() + 3600)  # a usage.json window full: the clear says it still holds
got = json.loads(subprocess.run(cli, capture_output=True, text=True, check=True).stdout)
assert got["cleared"] and got["reason"] == "usage_cap" and "usage.json" in got["note"], got
(HOME / "usage.json").unlink()
harness_limits.clear_caches()
assert subprocess.run(cli[:-1] + ["bogus"], capture_output=True, text=True).returncode == 2
# a record from before this change (seen as one string, no streak) still reads
(HOME / "provider-limits.json").write_text(json.dumps(json.loads((HOME / "provider-limits.json").read_text())
                                                     | {"pi": {"until": 1, "at": 0, "reason": "rate_limit", "seen": "abc123"}}))
harness_limits.clear_caches()
assert harness_limits.cap_until("pi") is None and harness_limits.note_screen_limit("pi", "You've hit your usage limit.", pane="x") > time.time()
harness_limits.clear_limit("pi")
# record_limit's other callers (auto, chat, harness) pass raw output: only the limit message's own countdown counts
assert harness_limits.record_limit("opencode", "notes: the token resets in 3 days\nYou've hit your usage limit.", now=1000.0) == 1000 + harness_limits.LIMIT_COOLDOWN
harness_limits.clear_limit("opencode")
assert harness.is_capped("agy") == "cooldown" and harness.is_capped("claude") is None
usage(claude=time.time() + 3600)  # claude out too: codex takes it
with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": AGY_SCREEN}}):
    w = {"id": "w", "next": {"owner": "agent", "action": "Fix CI"}, "agent": {"state": "done", "type": "agy", "pane_key": "t:l", "last": ""}}
    greenlight.agent_overlay(w, terms)
assert w["next"]["agent"] == "codex", w["next"]
usage(claude=time.time() + 3600, codex=time.time() + 3600)  # everyone out: the first other still names the handoff
assert greenlight.handoff_agent("agy") == "claude"
greenlight.CONFIG["agents"] = ["agy"]
assert greenlight.handoff_agent("agy") is None
greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]

reset()
# A pane with a known model and a model-specific cap leaves another pool on the same harness eligible.
scoped = {"id": "w", "agent": {"state": "done", "type": "agy", "model": "gemini-pro", "pane_key": "t:l"}}
with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": ["You have exhausted your daily quota on this model. Resets in 3h."]}}):
    greenlight.screen(scoped, terms)
assert harness.is_capped("agy", "gemini-pro") and not harness.is_capped("agy", "claude-sonnet")
assert not orchestrate.exhausted_of(scoped)
harness_limits.clear_limit("agy")

# ---- every pick skips a capped agent: the orchestrator's dispatch, the Basement's default agent, dash.py run's order
reset()
usage(agy=time.time() + 56 * 3600)  # the 12-10 reading: agy's window full for 56 h, nothing recorded yet
launched = []
r = row("first-pick")
with mock.patch.object(orchestrate, "launch", side_effect=lambda a, *x, **k: launched.append(a)):
    agent, err = orchestrate.dispatch(r, ws_state.load(r["card"]))
assert (agent, err, launched) == ("claude", "", ["claude"]), (agent, err, launched)
assert harness.uncapped_first(["agy", "claude", "codex"]) == ["claude", "codex", "agy"]
assert harness.uncapped_first(["antigravity", "claude"]) == ["claude", "antigravity"]  # Orca's name for agy
reset()
assert harness.uncapped_first(["agy", "claude", "codex"]) == ["agy", "claude", "codex"]  # no limit: config order
launched.clear()
with mock.patch.object(orchestrate, "launch", side_effect=lambda a, *x, **k: launched.append(a)):
    assert orchestrate.dispatch(r, ws_state.load(r["card"]))[0] == "agy"  # the reset passed (no limit known): agy is back

# ---- every agent capped: the row waits with the reset times, no launch and no question
usage(agy=time.time() + 56 * 3600, claude=time.time() + 3600, codex=time.time() + 7200)
r = row("all-out")
card = ws_state.load(r["card"])
why = orchestrate.quota_hold(r, card)
assert why and why.startswith("out of quota: agy until ") and "claude until" in why and "codex until" in why, why
launched.clear()
with mock.patch.object(orchestrate, "launch", side_effect=lambda a, *x, **k: launched.append(a)):
    agent, err = orchestrate.dispatch(r, card)
assert agent is None and err.startswith("rejected: out of quota") and not launched, (agent, err)
pinged = []
with mock.patch.object(orchestrate, "launch", side_effect=lambda a, *x, **k: launched.append(a)), \
        mock.patch.object(greenlight, "ping", side_effect=lambda *a, **k: pinged.append(a)):
    acts = orchestrate.plan([r], {r["card"]: card}, judge=False)
    assert acts[0]["do"] == "dispatch", acts
    done = orchestrate.act([r], {r["card"]: card}, acts)
assert not launched and not pinged and any("out of quota" in d for d in done), (done, pinged)
usage(agy=time.time() + 56 * 3600)
assert orchestrate.quota_hold(r, card) is None  # one agent with quota: it goes
# round 3: agy's pane still shows its limit line after the reset; it's a candidate again, not waiting on claude's and codex's
usage(claude=time.time() + 3600, codex=time.time() + 7200)
lapsed = row("lapsed", action="Fix CI [agy out of tokens: dispatch with claude]", nxt={"agent": "claude"},
             agent={"state": "done", "type": "agy", "last": "", "pane_key": "t:l"})
assert orchestrate.exhausted_of(lapsed) == {"agy"}  # no limit recorded for agy: the screen's word stands
harness_limits.note_screen_limit("agy", AGY_SCREEN[2], printed=time.time() - 60 * 3600)  # printed 60 h ago: lapsed
assert orchestrate.exhausted_of(lapsed) == set()
assert orchestrate.launch_hold(lapsed, ws_state.load(lapsed["card"]), exhausted=orchestrate.exhausted_of(lapsed)) is None
launched.clear()
with mock.patch.object(orchestrate, "launch", side_effect=lambda a, *x, **k: launched.append(a)):
    assert orchestrate.dispatch(lapsed, ws_state.load(lapsed["card"]), exhausted=orchestrate.exhausted_of(lapsed))[0] == "agy"
usage(agy=time.time() + 56 * 3600, claude=time.time() + 3600, codex=time.time() + 7200)
assert orchestrate.exhausted_of(lapsed) == {"agy"}  # still held: the handoff skips it

# ---- the stall guard: a dispatch that died on quota proved nothing about the situation, before and after the reset
reset()
s = "ci_green@abc"
handoff = row("handoff", action="Fix CI [agy out of tokens: dispatch with claude]", nxt={"agent": "claude"},
              agent={"state": "done", "type": "agy", "last": "", "pane_key": "t:l"})
card = ws_state.load(handoff["card"])
card["dispatches"] = [{"sig": s, "agent": "agy", "step": "ci_green", "ts": 1}]
assert orchestrate.fork(handoff, card) is None  # the scan names agy out of tokens: claude takes it, no question
card["dispatches"] = [{"sig": s, "agent": "agy", "step": "ci_green", "ts": 2}, {"sig": s, "agent": "claude", "step": "ci_green", "ts": 1}]
assert "a claude dispatch for this same situation" in (orchestrate.fork(handoff, card) or "")  # claude's own run did count
# a tick that sees the handoff marks the dead run on the card, so it still doesn't count once agy's quota is back
old = int(time.time()) - 600
card["dispatches"] = [{"sig": s, "agent": "agy", "step": "ci_green", "ts": old, "sha": "abc"}]
ws_state.save(card)
orchestrate.phase_cards([handoff])
card = ws_state.load(handoff["card"])
assert card["dispatches"][0].get("quota") is True and card["dispatches"][0].get("judged"), card["dispatches"][0]
quiet = handoff | {"next": handoff["next"] | {"action": "Fix CI (pipeline failed)", "agent": None}}  # reset passed: a plain prompt again
assert orchestrate.fork(quiet, card) is None
att = ws_state.stage_attempts(card, quiet)
assert att["count"] == 1 and not att["stuck"], att  # listed, but not stuck: auto-run and the dashboard carry on
# a run that failed on the work still counts, even while its agent is capped now
card["dispatches"] = [{"sig": s, "agent": "agy", "step": "ci_green", "ts": old, "sha": "abc"}]
usage(agy=time.time() + 56 * 3600)
assert orchestrate.fork(quiet, card) == f"a agy dispatch for this same situation ({s}) didn't move it"
assert ws_state.stage_attempts(card, quiet)["stuck"]
# round 2: while the handoff names agy, only agy's latest run is excused; its older real failures still count
card["dispatches"] = [{"sig": s, "agent": "agy", "step": "ci_green", "ts": old + 60, "sha": "abc"},
                      {"sig": s, "agent": "agy", "step": "ci_green", "ts": old, "sha": "abc", "judged": True}]
reset()
assert orchestrate.fork(handoff, card) is None  # claude hasn't tried this situation: the handoff goes (the rule before this change)
assert ws_state.stage_attempts(card, handoff)["stuck"]  # but agy's older real failure is counted
claude_tried = card["dispatches"] + [{"sig": s, "agent": "claude", "step": "ci_green", "ts": old - 60, "sha": "abc", "judged": True}]
assert orchestrate.fork(handoff, {**card, "dispatches": claude_tried}) == f"a agy dispatch for this same situation ({s}) didn't move it"
card["dispatches"] = card["dispatches"][:1]
assert orchestrate.fork(handoff, card) is None and not ws_state.stage_attempts(card, handoff)["stuck"]
# MAX_SAME_STEP: quota deaths on earlier commits don't use up the step's tries
card["dispatches"] = [{"sig": f"ci_green@{c}", "sha": c, "agent": "agy", "step": "ci_green", "ts": i, "quota": True} for i, c in enumerate("xyz")]
assert orchestrate.fork(quiet, card) is None
for d in card["dispatches"]:
    d.pop("quota")
assert "dispatches for step ci_green" in (orchestrate.fork(quiet, card) or "")
# #563: Codex out of its weekly quota prints a curly "You’ve", and its hook's error report is no question (ade_basement:
# done), so greenlight's own step goes on, never "agent is waiting on you" with nothing to ask
reset()
CODEX_OUT = ["› Verification passed. Take PR #563 out of draft.",
             "■ You’ve hit your usage limit. Visit https://chatgpt.com/settings/usage to purchase more credits or try again at Dec 18th, 2026 11:00 PM.",
             "──────────", "› Ask Codex to do anything", "──────────",
             "  GPT-6.3-Astra persistent · Context 60% used · host · ws · ws", "  ← for agents · ? for shortcuts"]
assert ade_common.screen_state(CODEX_OUT)["state"] == "rate_limited"
terms = {"w": [{"handle": "%1", "agentIdentity": "codex", "tabId": "basement", "leafId": "%1", "lastOutputAt": int(time.time() * 1000)}]}
w = {"id": "w", "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"},
     "agent": {"state": "done", "type": "codex", "pane_key": "basement:%1", "last": ""}}
with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": CODEX_OUT}}):
    greenlight.agent_overlay(w, terms)
assert w["agent"]["screen"]["state"] == "rate_limited" and w["agent"]["state"] == "done", w
assert w["next"]["owner"] == "greenlight" and w["next"]["action"] == "mark ready for review", w["next"]
harness_limits.clear_limit("codex")
print("ok")
