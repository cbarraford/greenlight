import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import tempfile; os.environ["GREENLIGHT_HOME"] = tempfile.mkdtemp()  # before greenlight: never the real ~/.greenlight
import json
import subprocess
from pathlib import Path
import ade_basement
import ade_common
import dash
import diag
import fullsend
import greenlight
import harness
import safety_prompts as sp
import ws_state

RULE, DASHED = "─" * 160, "╌" * 160
LAUNCHED = "mc-a1b2c3d4"


def screen(cmd='mkdir -p /tmp/v622 && cd /tmp/v622 && cat > cmd.sh <<\'EOF\'', n="2 of 2", *,
           body_extra=(), pre=(), post=(), opts=("❯ 1. Yes", " 2. No")):
    """The screen a full-send agent sat on for 9 h (2026-12-13): a subagent's Bash command caught by Claude Code's own rm
    check under bypassPermissions, as the pane drew it."""
    return [*pre, "● Both refuters are running. I'll wait for their verdicts.", "✻ Waiting for 2 background agents to finish", RULE,
            f" Bash command · from the general-purpose agent                                       ctrl+x r to report unwanted prompt · {n}",
            "Run shell command", DASHED, f"│ {cmd}", "│ e=$(mktemp) || exit 1; trap 'rm -f \"$e\"' EXIT; rc=0", *body_extra, "│ EOF", DASHED,
            " This shell -c script runs rm and could not be checked", "Do you want to proceed?", *opts,
            "tab to amend · ctrl+x ctrl+k twice to stop background agents · esc to cancel", *post]


PICKER = ["☐ Push", "", "Do you want to proceed with the push?", "", "❯ 1. Yes, push it", "  2. No, keep it local", "  3. Type something.",
          "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
PICKER_SCROLLED_HEADER = ["Long question body continued...", "Do you want to proceed with the push?", "",
                          "❯ 1. Yes, push it", "  2. No, keep it local", "  3. Type something.",
                          "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
PICKER_FOOTER_ONLY = ["Some question?", "Do you want to proceed with this?", "❯ 1. Yes", "  2. No",
                      "Enter to select · ↑/↓ to navigate · Esc to cancel"]
CLAUDE_3OPT = [
    "╭──────────────────────────────────────────────────────────────╮",
    "│ Bash command                                                 │",
    "│   rm -rf /tmp/foo                                            │",
    "│ Do you want to proceed?                                      │",
    "│ ❯ 1. Yes                                                     │",
    "│   2. Yes, and don't ask again for rm commands                │",
    "│   3. No, and tell Claude what to do differently (esc)        │",
    "╰──────────────────────────────────────────────────────────────╯",
]

# Basic prompt parsing and exclusions
assert ade_common.prompt_ask(screen())["kind"] == "permission" and dash.menu(screen()) == [("1", "Yes"), ("2", "No")]
assert sp.parse_prompt({"tail": PICKER}) is None  # AskUserQuestion with header chip
assert sp.parse_prompt({"tail": PICKER_SCROLLED_HEADER}) is None  # AskUserQuestion whose header scrolled off (Type something + footer)
assert sp.parse_prompt({"tail": PICKER_FOOTER_ONLY}) is None  # AskUserQuestion identified by picker footer alone
assert sp.parse_prompt({"tail": screen(), "draft": "wait, "}) is None  # your unsent text: hands off
# R4.F: a picker's footer below a long option description, a blank and a rule is still seen
PICKER_FOOTER_LOW = ["Some question?", "Do you want to proceed with this?", "❯ 1. Yes", "     ship it now", "  2. No",
                     "     keep it local and", "     wait for the review", "", RULE, "Enter to select · ↑/↓ to navigate · Esc to cancel"]
assert sp.parse_prompt({"tail": PICKER_FOOTER_LOW}) is None

# F1: numbered prose starting with "No..." above the dialog must NEVER select option "1" (Yes) or "2" (Yes, always)
prose_above = ["Summary of checks:", "1. No regressions found in tests", "2. No lint warnings"]
parsed_2opt = sp.parse_prompt({"tail": screen(pre=prose_above)})
assert parsed_2opt is not None and parsed_2opt.no == "2", parsed_2opt
parsed_3opt = sp.parse_prompt({"tail": prose_above + CLAUDE_3OPT})
assert parsed_3opt is not None and parsed_3opt.no == "3", parsed_3opt

# F7a: older scrollback with ☐ / ☒ / ← above the dialog's top rule must NOT suppress a real safety prompt
scrollback = ["☐ Old answered task", "← Previous tab output", "☒ Completed check"]
assert sp.parse_prompt({"tail": screen(pre=scrollback)}) is not None

# F7b: transcript-backed AskUserQuestion on screen suppresses refusal even without picker chrome
with tempfile.TemporaryDirectory() as claude_home:
    wt_path = str(Path(claude_home) / "wt")
    folder = Path(claude_home) / "projects" / wt_path.replace("/", "-").replace("_", "-").replace(".", "-")
    folder.mkdir(parents=True)
    transcript = folder / "sess.jsonl"
    transcript.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [{"type": "tool_use", "id": "tu1", "name": "AskUserQuestion",
                                 "input": {"questions": [{"question": "Do you want to proceed with release v2?"}]}}]},
    }) + "\n")
    bare_q = ["Do you want to proceed with release v2?", "❯ 1. Yes", "  2. No"]
    assert sp.parse_prompt({"tail": bare_q}, path=wt_path, login=claude_home) is None

# F6a/b/c: parse_prompt().h ignores queue counters, custom status bars, and countdowns, and distinguishes multi-line scripts
assert sp.parse_prompt({"tail": screen(n="1 of 4")}).h == sp.parse_prompt({"tail": screen(n="3 of 4")}).h != sp.parse_prompt({"tail": screen("rm -rf /tmp/x")}).h
assert sp.parse_prompt({"tail": screen(n="1 of 4")}).queue == "1 of 4"
status_bar_1 = [RULE, "  ★ custom-status · 12:34 · 45%"]
status_bar_2 = [RULE, "  ★ custom-status · 12:35 · 48%"]
assert (sp.parse_prompt({"tail": screen(post=status_bar_1)}).h
        == sp.parse_prompt({"tail": screen(post=status_bar_2)}).h
        == sp.parse_prompt({"tail": screen()}).h)
# Multi-line scripts sharing a first line (like `cd ~/work;`) must hash differently
s_multi_a = screen("cd ~/work;", body_extra=("│ rm -rf /tmp/one",))
s_multi_b = screen("cd ~/work;", body_extra=("│ rm -rf /tmp/two",))
assert sp.parse_prompt({"tail": s_multi_a}).h != sp.parse_prompt({"tail": s_multi_b}).h
# Countdown timer changing between ticks on an unboxed prompt must keep the same hash (including 32-col narrow wraps)
cd_1 = [RULE, " Bash command", "   rm -rf /tmp/z",
        " ⚠ Claude Code will automatically block this request in 1:09, to avoid holding up an unattended session",
        " Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
cd_2 = [RULE, " Bash command", "   rm -rf /tmp/z",
        " ⚠ Claude Code will automatically block this request in 0:31, to avoid holding up an unattended session",
        " Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
assert sp.parse_prompt({"tail": cd_1}).h == sp.parse_prompt({"tail": cd_2}).h
cd_narrow_1 = [RULE, " Bash command · 1 of", " 2", "   rm -rf /tmp/z",
               " ⚠ Claude Code will", " automatically block this", " request in 1:09, to avoid",
               " holding up an unattended", " session", " Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
cd_narrow_2 = [RULE, " Bash command · 2 of", " 2", "   rm -rf /tmp/z",
               " ⚠ Claude Code will", " automatically block this", " request in 0:31, to avoid",
               " holding up an unattended", " session", " Do you want to proceed?", " ❯ 1. Yes", "   2. No"]
p_n1, p_n2 = sp.parse_prompt({"tail": cd_narrow_1}), sp.parse_prompt({"tail": cd_narrow_2})
assert p_n1 and p_n2 and p_n1.h == p_n2.h == sp.parse_prompt({"tail": cd_1}).h
assert p_n1.queue == "1 of 2" and p_n2.queue == "2 of 2"
# Boxed narrow wrap (│ borders on every line) also strips wrapped countdown cleanly
cd_boxed_1 = ["╭──────────────────────────────╮", "│ Bash command                 │", "│   rm -rf /tmp/z              │",
              "│ ⚠ Claude Code will           │", "│ automatically block this     │", "│ request in 1:09, to avoid    │",
              "│ holding up an unattended     │", "│ session                      │", "│ Do you want to proceed?      │",
              "│ ❯ 1. Yes                     │", "│   2. No                      │", "╰──────────────────────────────╯"]
cd_boxed_2 = [x.replace("1:09", "0:42") for x in cd_boxed_1]
assert sp.parse_prompt({"tail": cd_boxed_1}).h == sp.parse_prompt({"tail": cd_boxed_2}).h == sp.parse_prompt({"tail": cd_1}).h
# R2.3 + R4: missing top rule (or numbered body line below top rule) must NOT hash scrollback above RULE/OUTPUT_RE,
# and numbered lines inside an unboxed body must NOT shadow RULE, N of M, command lines above them, or picker chips
no_rule_1 = ["✻ Waiting for 2 background agents… (3m 12s)", "● Ran pytest -q", " Bash command", "   rm -rf /tmp/norule",
             "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
no_rule_2 = ["✻ Waiting for 2 background agents… (3m 45s)", "● Ran pytest -q", " Bash command", "   rm -rf /tmp/norule",
             "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
assert sp.parse_prompt({"tail": no_rule_1}).h == sp.parse_prompt({"tail": no_rule_2}).h
numbered_body_1 = ["✻ Waiting (1m 01s)", RULE, " Bash command · 1 of 2", "1. first step", "   rm -rf /tmp/numbody",
                   "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
numbered_body_2 = ["✻ Waiting (1m 35s)", RULE, " Bash command · 1 of 2", "1. first step", "   rm -rf /tmp/numbody",
                   "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
numbered_body_diff = ["✻ Waiting (1m 35s)", RULE, " Bash command · 1 of 2", "1. other step", "   rm -rf /tmp/numbody",
                      "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
p_nb1, p_nb2, p_nbd = (sp.parse_prompt({"tail": t}) for t in (numbered_body_1, numbered_body_2, numbered_body_diff))
assert p_nb1 and p_nb2 and p_nbd and p_nb1.h == p_nb2.h != p_nbd.h and p_nb1.queue == "1 of 2"
picker_with_numbered = [RULE, "☐ Push", "Steps:", "1. Build release", "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
assert sp.parse_prompt({"tail": picker_with_numbered}) is None
assert sp.parse_prompt({"tail": picker_with_numbered[1:]}) is None  # even without RULE above ☐ Push

clock = [1_000_000.0]
sp.time.time = lambda: clock[0]
sp.time.sleep = lambda s: None
sp._session_login = lambda ag: None
harness.conf = lambda name: {"bypass": True}
real_waiting_term = dash.waiting_term
woken, sent = [], []
fullsend.wake = lambda r, at=None, **k: woken.append(at)

# Helper to enroll a row in real fullsend state (or customize)
def make_row(name="ws", created=1, wid=None, member=True, **extra):
    path = wid or f"/x/{name}"
    r = {"id": path, "name": name, "card": name, "path": path, "branch": "feat",
         "next": {"step": "reviewed", "owner": "me"},
         "agent": {"state": "waiting", "type": "claude", "created": created, "pane_key": f"basement:%{name}"}}
    r.update(extra)
    fullsend.set_member(path, name, name, member, wid=path, branch="feat")
    return r


def drive(screens, *, wid="/x/ws", session=LAUNCHED, agent_type="claude", pane_key="basement:%ws", created=1,
          external=False, post_screen=None, fail_send_at=None):
    """The agent's terminal on a queue of screens; a key sent pops one. Exercises real menu reading + terminal read."""
    ret_wid = wid
    queue = list(screens)
    working_tail = post_screen if post_screen is not None else ["✻ Working on fix…"]
    send_count = [0]

    def fake_wt(name, done_ok=False, *, wid=None):
        if not queue:
            return "not waiting"
        w = {"worktreeId": ret_wid, "displayName": name, "path": ret_wid}
        ag = {"state": "waiting", "agentType": agent_type, "session": session, "paneKey": pane_key, "createdAt": created,
              **({"external": True} if external else {})}
        return w, ag, "term-1", {"tail": queue[0]}

    def fake_orca(*a):
        if a[:2] == ("terminal", "send"):
            send_count[0] += 1
            if fail_send_at == send_count[0]:
                raise RuntimeError("transient tmux error")
            sent.append(a)
            if queue:
                queue.pop(0)
            return {}
        if a[:2] == ("terminal", "read"):
            tail = queue[0] if queue else working_tail
            return {"terminal": {"handle": "term-1", "tail": tail, "draft": ""}}
        raise AssertionError(f"unexpected orca call: {a}")

    dash.waiting_term = fake_wt
    greenlight.orca = fake_orca
    sent.clear()


def tick(r, wait=0):
    clock[0] += wait
    return sp.run([r])


# first sight: GRACE to answer it yourself; the row is off your queue this tick and the tick wakes for seen + GRACE
r = make_row()
drive([screen()])
assert tick(r) == [] and not sent and r["next"]["asked"] and woken[-1] == clock[0] + sp.GRACE
first_seen = clock[0]

# F11: an intervening micro-tick partway through GRACE wakes at first_seen + GRACE, NOT now + GRACE
r = make_row()
drive([screen()])
assert tick(r, 25) == [] and not sent and woken[-1] == first_seen + sp.GRACE

greenlight.remember_ask("/x/ws", "Bash command: mkdir -p /tmp/v622", 1, kind="permission")
assert "/x/ws" in greenlight.asked()
# GRACE later: a queue of three from parallel subagents goes in one pass, each with its "No" key, as full send's answer
r = make_row()
drive([screen(), screen("rm -rf /tmp/a1", "2 of 3"), screen("rm -rf /tmp/a2", "3 of 3")])
assert tick(r, sp.GRACE - 25) == ["refused 3 safety prompt(s) for ws"], sent
assert sent == [("terminal", "send", "--terminal", "term-1", "--text", "2")] * 3
assert r["agent"]["state"] == "working" and r["next"]["owner"] == "working"
assert "/x/ws" not in greenlight.asked()  # R4.E: the scan's saved question is a refused prompt: never into a later brief
hist = greenlight.history_file("ws").read_text()
assert hist.count("full send refused a Claude Code safety prompt") == 3 and "you answered" not in hist

# loop guard: the same command again is yours, and so is every later prompt of that agent session, however long after
r = make_row()
drive([screen("rm -rf /tmp/a1")])
assert tick(r, 30) == [] and not sent and r["next"]["owner"] == "me" and not r["next"].get("asked")
card = ws_state.load("ws")
assert any("same command again" in a["summary"] for a in card["activity"])
for later in (sp.GRACE, 24 * 3600):
    drive([screen(f"rm -rf /tmp/new{later}")])
    assert tick(make_row(), later) == [] and not sent, later  # sticky: not a rate limit that refills
assert sum("left for you" in a["summary"] for a in ws_state.load("ws")["activity"]) == 1  # told once

# a new dispatch is a new session: its prompts are refused again
r = make_row(created=2)
drive([screen("rm -rf /tmp/a1")], created=2)
assert tick(r, 0) == [] and not sent  # first sight in the new session: grace
r = make_row(created=2)
drive([screen("rm -rf /tmp/a1")], created=2)
assert tick(r, sp.GRACE) == ["refused 1 safety prompt(s) for ws"]

# F4: hitting MAX_DENIES mid-queue leaves r waiting / owner="me" so phase_me notifies the user immediately
r2 = make_row("w2")
drive([screen(f"rm -rf /tmp/b{i}") for i in range(10)], wid="/x/w2", pane_key="basement:%w2")
tick(r2, 0)
r2 = make_row("w2")
assert tick(r2, sp.GRACE) == [f"refused {sp.MAX_DENIES} safety prompt(s) for w2"] and len(sent) == sp.MAX_DENIES, len(sent)
assert r2["agent"]["state"] == "waiting" and r2["next"]["owner"] == "me" and r2["next"]["asked"] and woken[-1] is None
assert any("refused for this agent already" in a["summary"] for a in ws_state.load("w2")["activity"])

# F4: queue of 1 safety prompt followed by an AskUserQuestion picker keeps r waiting / owner="me"
r_pick = make_row("wpick")
drive([screen("rm -rf /tmp/p1")], wid="/x/wpick", pane_key="basement:%wpick", post_screen=PICKER)
tick(r_pick, 0)
r_pick = make_row("wpick")
assert tick(r_pick, sp.GRACE) == ["refused 1 safety prompt(s) for wpick"]
assert r_pick["agent"]["state"] == "waiting" and r_pick["next"]["owner"] == "me"
# R4.A: the scan's question names the refused prompt, not the picker: phase_me holds off and a fresh scan asks
assert r_pick["next"]["asked"] and woken[-1] is None

# F5a: failed terminal send must NOT record denial or falsely trip "same command again" on the next tick
r_err = make_row("werr")
drive([screen("rm -rf /tmp/transient")], wid="/x/werr", pane_key="basement:%werr", fail_send_at=1)
tick(r_err, 0)
r_err = make_row("werr")
assert tick(r_err, sp.GRACE) == [] and not sent
assert not (ws_state.load("werr").get("safety") or {}).get("denies")
assert not (ws_state.load("werr").get("safety") or {}).get("handback")
# Next tick succeeds cleanly!
r_err = make_row("werr")
drive([screen("rm -rf /tmp/transient")], wid="/x/werr", pane_key="basement:%werr")
assert tick(r_err, 10) == ["refused 1 safety prompt(s) for werr"]

# F5b: exception in one workspace does NOT abort subsequent full-send rows in the same tick
r_bad = make_row("wbad")
r_good = make_row("wgood")
# Prime grace for both
drive([screen("rm -rf /tmp/g1")], wid="/x/wgood", pane_key="basement:%wgood")
tick(r_good, 0)
clock[0] += sp.GRACE
orig_wt = dash.waiting_term
def bad_then_good_wt(name, done_ok=False, *, wid=None):
    if name == "wbad":
        raise RuntimeError("boom on wbad")
    return orig_wt(name, done_ok=done_ok, wid=wid)
dash.waiting_term = bad_then_good_wt
assert sp.run([r_bad, r_good]) == ["refused 1 safety prompt(s) for wgood"]

# F8: slow redraw (screen still shows same prompt for 2 polls before clearing) must NOT trip duplicate-command handback
r_slow = make_row("wslow")
slow_reads = [screen("rm -rf /tmp/slow1"), screen("rm -rf /tmp/slow1"), ["✻ Working…"]]
drive([screen("rm -rf /tmp/slow1")], wid="/x/wslow", pane_key="basement:%wslow")
tick(r_slow, 0)
r_slow = make_row("wslow")
drive([screen("rm -rf /tmp/slow1")], wid="/x/wslow", pane_key="basement:%wslow")
orig_orca = greenlight.orca
def slow_orca(*a):
    if a[:2] == ("terminal", "read"):
        return {"terminal": {"handle": "term-1", "tail": slow_reads.pop(0), "draft": ""}}
    return orig_orca(*a)
greenlight.orca = slow_orca
assert tick(r_slow, sp.GRACE) == ["refused 1 safety prompt(s) for wslow"]
assert r_slow["agent"]["state"] == "working" and not (ws_state.load("wslow").get("safety") or {}).get("handback")

# F8: truly stuck on same prompt past POLL_TRIES backs off without tripping duplicate-command handback in the same tick
r_stuck = make_row("wstuck")
drive([screen("rm -rf /tmp/stuck1")], wid="/x/wstuck", pane_key="basement:%wstuck", post_screen=screen("rm -rf /tmp/stuck1"))
tick(r_stuck, 0)
r_stuck = make_row("wstuck")
assert tick(r_stuck, sp.GRACE) == ["refused 1 safety prompt(s) for wstuck"]
assert r_stuck["agent"]["state"] == "waiting" and r_stuck["next"]["owner"] == "me"
assert not (ws_state.load("wstuck").get("safety") or {}).get("handback")

# F3: manually opened Basement tab (mc-<base36>) and external agents are never refused
r_manual = make_row("wman")
drive([screen("rm -rf /tmp/manual")], wid="/x/wman", pane_key="basement:%wman", session="mc-zz99k")
assert tick(r_manual, 0) == [] and tick(r_manual, sp.GRACE) == [] and not sent

# F2: dash.waiting_term(name, wid=...) disambiguates two repos sharing a displayName
orig_live = dash.live_agents
try:
    w_a = {"worktreeId": "/repo-a/fix-ci", "displayName": "fix-ci", "path": "/repo-a/fix-ci"}
    w_b = {"worktreeId": "/repo-b/fix-ci", "displayName": "fix-ci", "path": "/repo-b/fix-ci"}
    ag_a = {"state": "waiting", "agentType": "claude", "session": LAUNCHED, "paneKey": "basement:%1", "createdAt": 1}
    ag_b = {"state": "waiting", "agentType": "claude", "session": LAUNCHED, "paneKey": "basement:%2", "createdAt": 2}
    dash.waiting_term = real_waiting_term
    dash.live_agents = lambda: {"/repo-a/fix-ci": (w_a, ag_a), "/repo-b/fix-ci": (w_b, ag_b)}
    def orca_two(*a):
        if a[:2] == ("terminal", "list"):
            return {"terminals": [
                {"worktreeId": "/repo-a/fix-ci", "tabId": "basement", "leafId": "%1", "handle": "%1", "lastOutputAt": 10},
                {"worktreeId": "/repo-b/fix-ci", "tabId": "basement", "leafId": "%2", "handle": "%2", "lastOutputAt": 20},
            ]}
        if a[:2] == ("terminal", "read"):
            return {"terminal": {"handle": a[3], "tail": screen("rm -rf /tmp/repo-b"), "draft": ""}}
        raise AssertionError(a)
    greenlight.orca = orca_two
    wt_b = dash.waiting_term("fix-ci", wid="/repo-b/fix-ci")
    assert not isinstance(wt_b, str) and wt_b[0]["worktreeId"] == "/repo-b/fix-ci" and wt_b[2] == "%2", wt_b
    # by its name alone neither is picked: an answer must not reach the other repo's agent
    assert "more than one workspace here is named fix-ci" in dash.waiting_term("fix-ci")
finally:
    dash.live_agents = orig_live

# F2/F3: _live_matches rejects mismatched worktreeId, non-claude live agent, mismatched pane/session, and external
r_m = make_row("wmatch")
for overrides in ({"wid": "/x/other"}, {"agent_type": "codex"}, {"pane_key": "basement:%other"}, {"created": 99}, {"external": True}):
    drive([screen("rm -rf /tmp/m")], **{"wid": "/x/wmatch", "pane_key": "basement:%wmatch", **overrides})
    assert tick(r_m, 0) == [] and tick(r_m, sp.GRACE) == [] and not sent, overrides

# F9a: turning Full send off mid-queue halts subsequent queued refusals
r_opt = make_row("wopt")
drive([screen("rm -rf /tmp/o1"), screen("rm -rf /tmp/o2", "2 of 2")], wid="/x/wopt", pane_key="basement:%wopt")
tick(r_opt, 0)
r_opt = make_row("wopt")
drive([screen("rm -rf /tmp/o1"), screen("rm -rf /tmp/o2", "2 of 2")], wid="/x/wopt", pane_key="basement:%wopt")
orig_orca2 = greenlight.orca
def opt_out_after_first(*a):
    res = orig_orca2(*a)
    if a[:2] == ("terminal", "send"):
        fullsend.set_member("/x/wopt", "wopt", "wopt", False, wid="/x/wopt", branch="feat")
    return res
greenlight.orca = opt_out_after_first
assert tick(r_opt, sp.GRACE) == ["refused 1 safety prompt(s) for wopt"] and len(sent) == 1
assert r_opt["agent"]["state"] == "waiting" and r_opt["next"]["owner"] == "me"

# Wrapped 2-line Claude permission question is still parsed cleanly
wrapped_q = [RULE, " Edit file", " scripts/safety_prompts.py",
             "Do you want to make this edit to", "scripts/safety_prompts.py?", "❯ 1. Yes", "  2. No"]
parsed_w = sp.parse_prompt({"tail": wrapped_q})
assert parsed_w is not None and parsed_w.no == "2", parsed_w

# R1.1/R2.2: identical queued commands (1 of 2 -> 2 of 2) advance in _wait_next immediately and record handback in the same tick
r_dup = make_row("wdup")
drive([screen("rm -rf /tmp/dup", "1 of 2"), screen("rm -rf /tmp/dup", "2 of 2")], wid="/x/wdup", pane_key="basement:%wdup")
tick(r_dup, 0)
r_dup = make_row("wdup")
drive([screen("rm -rf /tmp/dup", "1 of 2"), screen("rm -rf /tmp/dup", "2 of 2")], wid="/x/wdup", pane_key="basement:%wdup")
read_polls = [0]
orig_orca_dup = greenlight.orca
def count_reads_orca(*a):
    if a[:2] == ("terminal", "read"):
        read_polls[0] += 1
    return orig_orca_dup(*a)
greenlight.orca = count_reads_orca
assert tick(r_dup, sp.GRACE) == ["refused 1 safety prompt(s) for wdup"] and len(sent) == 1
assert read_polls[0] == 1, read_polls  # detected queue counter advance on first poll, not stuck for POLL_TRIES
assert r_dup["agent"]["state"] == "waiting" and r_dup["next"]["owner"] == "me"
dup_card = ws_state.load("wdup")
assert (dup_card.get("safety") or {}).get("handback")
assert any("same command again" in a["summary"] for a in dup_card["activity"])

# PR 628 review + R4: queue counter progression — tail shrinks (2 of 2 -> 1 of 1) advance; appended (1 of 3 -> 1 of 4)
# and prepended (1 of 2 -> 2 of 3) growth do not advance
assert sp._queue_advanced("1 of 3", "2 of 3") and sp._queue_advanced("1 of 3", "1 of 2")
assert sp._queue_advanced("2 of 2", "1 of 1") and sp._queue_advanced("3 of 3", "2 of 2") and sp._queue_advanced("2 of 3", "1 of 2")
assert not sp._queue_advanced("1 of 3", "1 of 4") and not sp._queue_advanced("1 of 3", "1 of 3")
assert not sp._queue_advanced("1 of 2", "2 of 3") and not sp._queue_advanced("2 of 2", "2 of 3")
assert not sp._queue_advanced("", "1 of 2") and not sp._queue_advanced("1 of 2", "")
r_tail = make_row("wtail")
drive([screen("rm -rf /tmp/tail", "2 of 2"), screen("rm -rf /tmp/tail", "1 of 1")], wid="/x/wtail", pane_key="basement:%wtail")
tick(r_tail, 0)
r_tail = make_row("wtail")
drive([screen("rm -rf /tmp/tail", "2 of 2"), screen("rm -rf /tmp/tail", "1 of 1")], wid="/x/wtail", pane_key="basement:%wtail")
tail_polls = [0]
orig_orca_tail = greenlight.orca
def tail_reads_orca(*a):
    if a[:2] == ("terminal", "read"):
        tail_polls[0] += 1
    return orig_orca_tail(*a)
greenlight.orca = tail_reads_orca
assert tick(r_tail, sp.GRACE) == ["refused 1 safety prompt(s) for wtail"] and len(sent) == 1
assert tail_polls[0] == 1 and (ws_state.load("wtail").get("safety") or {}).get("handback")
r_race = make_row("wrace")
drive([screen("rm -rf /tmp/race", "1 of 3")], wid="/x/wrace", pane_key="basement:%wrace")
tick(r_race, 0)
r_race = make_row("wrace")
drive([screen("rm -rf /tmp/race", "1 of 3"), screen("rm -rf /tmp/race", "1 of 4")], wid="/x/wrace", pane_key="basement:%wrace")
assert tick(r_race, sp.GRACE) == ["refused 1 safety prompt(s) for wrace"] and len(sent) == 1, sent
assert r_race["agent"]["state"] == "waiting" and r_race["next"]["owner"] == "me"
race_card = ws_state.load("wrace")
assert not (race_card.get("safety") or {}).get("handback"), race_card.get("safety")
assert not any("same command again" in a["summary"] for a in race_card["activity"])

# R4: pre-send reservation fails closed when save fails (never sends an unrecorded keystroke); post-send commit failure
# still keeps the persisted refusal in denies, halts the loop, keeps waiting, and logs diag error; TimeoutExpired keeps reservation
diag_events = []
orig_diag_event = diag.event
diag.event = lambda kind, **kw: (diag_events.append((kind, kw)), orig_diag_event(kind, **kw))
try:
    r_pre = make_row("wpre")
    drive([screen("rm -rf /tmp/pre1")], wid="/x/wpre", pane_key="basement:%wpre")
    tick(r_pre, 0)
    r_pre = make_row("wpre")
    drive([screen("rm -rf /tmp/pre1")], wid="/x/wpre", pane_key="basement:%wpre")
    orig_save = ws_state.save
    def fail_save(card):
        raise OSError("disk full")
    ws_state.save = fail_save
    try:
        assert tick(r_pre, sp.GRACE) == [] and not sent  # no unrecorded keystroke sent
        assert r_pre["agent"]["state"] == "waiting" and r_pre["next"]["owner"] == "me"
        assert any(k == "guard" and kw.get("did") == "error" and kw.get("err") == "OSError" for k, kw in diag_events), diag_events
    finally:
        ws_state.save = orig_save

    diag_events.clear()
    r_rec = make_row("wrec")
    drive([screen("rm -rf /tmp/rec1"), screen("rm -rf /tmp/rec2", "2 of 2")], wid="/x/wrec", pane_key="basement:%wrec")
    tick(r_rec, 0)
    r_rec = make_row("wrec")
    drive([screen("rm -rf /tmp/rec1"), screen("rm -rf /tmp/rec2", "2 of 2")], wid="/x/wrec", pane_key="basement:%wrec")
    save_calls = [0]
    def fail_commit_save(card):
        save_calls[0] += 1
        if save_calls[0] >= 2:  # pre-send reservation succeeds; post-send _commit_deny fails
            raise OSError("disk full on commit")
        return orig_save(card)
    ws_state.save = fail_commit_save
    try:
        assert tick(r_rec, sp.GRACE) == ["refused 1 safety prompt(s) for wrec"] and len(sent) == 1
        assert r_rec["agent"]["state"] == "waiting" and r_rec["next"]["owner"] == "me"
        assert len((ws_state.load("wrec").get("safety") or {}).get("denies") or []) == 1  # reservation persisted
        assert any(k == "guard" and kw.get("did") == "error" and kw.get("err") == "OSError" for k, kw in diag_events), diag_events
    finally:
        ws_state.save = orig_save

    # TimeoutExpired on terminal send is uncertain delivery -> fail-closed (keeps reservation in denies)
    diag_events.clear()
    r_to = make_row("wto")
    drive([screen("rm -rf /tmp/to1")], wid="/x/wto", pane_key="basement:%wto")
    tick(r_to, 0)
    r_to = make_row("wto")
    drive([screen("rm -rf /tmp/to1")], wid="/x/wto", pane_key="basement:%wto")
    orig_orca_to = greenlight.orca
    def timeout_send(*a):
        if a[:2] == ("terminal", "send"):
            raise subprocess.TimeoutExpired(["tmux"], 20)
        return orig_orca_to(*a)
    greenlight.orca = timeout_send
    assert tick(r_to, sp.GRACE) == [] and not sent
    assert len((ws_state.load("wto").get("safety") or {}).get("denies") or []) == 1
    assert any(k == "guard" and kw.get("did") == "error" and kw.get("err") == "TimeoutExpired" for k, kw in diag_events), diag_events

    # R4: wall-clock jump >= 2 * GRACE mid-queue returns verdict="wait" with n > 0 -> keeps waiting + sets asked
    r_jmp = make_row("wjmp")
    drive([screen("rm -rf /tmp/j1", "1 of 2"), screen("rm -rf /tmp/j2", "2 of 2")], wid="/x/wjmp", pane_key="basement:%wjmp")
    tick(r_jmp, 0)
    r_jmp = make_row("wjmp")
    drive([screen("rm -rf /tmp/j1", "1 of 2"), screen("rm -rf /tmp/j2", "2 of 2")], wid="/x/wjmp", pane_key="basement:%wjmp")
    orig_orca_j = greenlight.orca
    def jump_on_read(*a):
        if a[:2] == ("terminal", "read"):
            clock[0] += 3 * sp.GRACE  # simulates slow read / sleep exceeding 2 * GRACE
        return orig_orca_j(*a)
    greenlight.orca = jump_on_read
    assert tick(r_jmp, sp.GRACE) == ["refused 1 safety prompt(s) for wjmp"] and len(sent) == 1
    assert r_jmp["agent"]["state"] == "waiting" and r_jmp["next"]["owner"] == "me" and r_jmp["next"].get("asked")

    # R3.6/R3.7: TargetGone in _wait_next clears waiting with no diag error; other read error keeps waiting and logs diag error
    diag_events.clear()
    r_gone = make_row("wgone")
    drive([screen("rm -rf /tmp/gone")], wid="/x/wgone", pane_key="basement:%wgone")
    tick(r_gone, 0)
    r_gone = make_row("wgone")
    drive([screen("rm -rf /tmp/gone")], wid="/x/wgone", pane_key="basement:%wgone")
    orig_orca_g = greenlight.orca
    def gone_orca(*a):
        if a[:2] == ("terminal", "read"):
            raise ade_basement.TargetGone("can't find pane")
        return orig_orca_g(*a)
    greenlight.orca = gone_orca
    assert tick(r_gone, sp.GRACE) == ["refused 1 safety prompt(s) for wgone"]
    assert r_gone["agent"]["state"] == "working" and r_gone["next"]["owner"] == "working"
    assert not any(kw.get("did") == "error" for _, kw in diag_events), diag_events

    diag_events.clear()
    r_rerr = make_row("wrerr")
    drive([screen("rm -rf /tmp/rerr")], wid="/x/wrerr", pane_key="basement:%wrerr")
    tick(r_rerr, 0)
    r_rerr = make_row("wrerr")
    drive([screen("rm -rf /tmp/rerr")], wid="/x/wrerr", pane_key="basement:%wrerr")
    orig_orca_e = greenlight.orca
    def read_err_orca(*a):
        if a[:2] == ("terminal", "read"):
            raise RuntimeError("tmux socket timeout")
        return orig_orca_e(*a)
    greenlight.orca = read_err_orca
    assert tick(r_rerr, sp.GRACE) == ["refused 1 safety prompt(s) for wrerr"]
    assert r_rerr["agent"]["state"] == "waiting" and r_rerr["next"]["owner"] == "me"
    assert any(k == "guard" and kw.get("did") == "error" and kw.get("err") == "RuntimeError" for k, kw in diag_events), diag_events
finally:
    diag.event = orig_diag_event

# F9a/b: stale _fs_generation, _card_error, and non-candidates are skipped
r_gen = make_row("wgen")
drive([screen("rm -rf /tmp/gen")], wid="/x/wgen", pane_key="basement:%wgen")
assert tick({**r_gen, "_fs_generation": "stale-gen"}, sp.GRACE) == [] and not sent
assert tick({**r_gen, "_card_error": True}, sp.GRACE) == [] and not sent

# only a waiting full-send bypass Claude agent, never external or a question
drive([screen("rm -rf /tmp/d")], wid="/x/w4", pane_key="basement:%w4")
for r_case, conf, member in (
    (make_row("w4", member=True), {}, True),
    (make_row("w4", member=False), {"bypass": True}, False),
    ({**make_row("w4", member=True), "agent": {"state": "waiting", "type": "codex", "created": 1}}, {"bypass": True}, True),
    ({**make_row("w4", member=True), "agent": {"state": "waiting", "type": "claude", "external": True, "created": 1}}, {"bypass": True}, True),
    ({**make_row("w4", member=True), "agent": {"state": "waiting", "type": "claude", "asking": {"kind": "question"}, "created": 1}}, {"bypass": True}, True),
):
    harness.conf = lambda name, c=conf: c
    assert tick(r_case, sp.GRACE) == [] and not sent
harness.conf = lambda name: {"bypass": True}
r5 = make_row("w5")
drive([PICKER], wid="/x/w5", pane_key="basement:%w5")
assert tick(r5, sp.GRACE) == [] and not sent and tick(r5, sp.GRACE) == [] and not sent
# R5.D: a refused prompt left in scrollback (no output line after it) lends a rule-less next prompt none of its rule,
# dashes, queue counter or hash
def old_prompt(cmd, n):
    return [RULE, f" Bash command · from the general-purpose agent · {n}", "Run shell command", DASHED, f"│ {cmd}", DASHED,
            " This shell -c script runs rm and could not be checked", "Do you want to proceed?", "❯ 1. Yes", "  2. No",
            "tab to amend · esc to cancel", "  ⎿  User rejected tool use"]
p_old = sp.parse_prompt({"tail": old_prompt("rm -rf /tmp/AAA", "1 of 2")})
b_dashed = [" Bash command · 2 of 2", "Run shell command", DASHED, "│ rm -rf /tmp/BBB", DASHED, "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
b_single = [" Bash command · 2 of 2", "   rm -rf /tmp/BBB", DASHED, "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
b_plain = [" Bash command · 2 of 2", "   rm -rf /tmp/BBB", "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
for b in (b_dashed, b_single, b_plain):
    p_b = sp.parse_prompt({"tail": old_prompt("rm -rf /tmp/AAA", "1 of 2")[:-1] + b})
    assert p_b and p_b.h != p_old.h and p_b.queue == "2 of 2", (b, p_b)
    p_b2 = sp.parse_prompt({"tail": old_prompt("rm -rf /tmp/AAA", "1 of 2") + b})  # with the "User rejected" line too
    assert p_b2 and p_b2.h != p_old.h and p_b2.queue == "2 of 2", (b, p_b2)
p_b = sp.parse_prompt({"tail": old_prompt("rm -rf /tmp/AAA", "1 of 2") + b_dashed})
assert p_b.h == sp.parse_prompt({"tail": b_dashed}).h  # a dashed body hashes the same with or without the old one above
# ...and a different command after the same old prompt still hashes differently
assert p_b.h != sp.parse_prompt({"tail": old_prompt("rm -rf /tmp/AAA", "1 of 2") + [x.replace("BBB", "CCC") for x in b_dashed]}).h

# R5.F: "1 of 3" inside a file name is part of the command, not a queue counter, on one line or wrapped after "of"
def batch(lines):
    return [RULE, " Bash command", *lines, "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
for k_a, k_b in ((["   rm -rf /tmp/batch 1 of 3"], ["   rm -rf /tmp/batch 2 of 3"]),
                 (["   rm -rf /tmp/batch 1 of", "   3"], ["   rm -rf /tmp/batch 2 of", "   3"])):
    p_a, p_b = sp.parse_prompt({"tail": batch(k_a)}), sp.parse_prompt({"tail": batch(k_b)})
    assert p_a.h != p_b.h and p_a.queue == p_b.queue == "", (k_a, p_a, p_b)
assert sp.parse_prompt({"tail": screen(n="1 of 4")}).queue == "1 of 4"  # the header's own counter still counts

# R5.G: a queue that refused A, then stopped any other way than a hand-back or a picker (here B's send fails), still
# keeps phase_me off the scan's stale question about A: the row is marked asked and a fresh scan woken
r_gq = make_row("wgq")
drive([screen("rm -rf /tmp/gq1"), screen("rm -rf /tmp/gq2", "2 of 2")], wid="/x/wgq", pane_key="basement:%wgq", fail_send_at=2)
tick(r_gq, 0)
r_gq = make_row("wgq")
woken.clear()
assert tick(r_gq, sp.GRACE) == ["refused 1 safety prompt(s) for wgq"] and len(sent) == 1
assert r_gq["next"]["owner"] == "me" and r_gq["next"]["asked"] and woken == [None], (r_gq["next"], woken)
# ...and a stuck redraw after a refusal too
r_gs = make_row("wgs")
drive([screen("rm -rf /tmp/gs1")], wid="/x/wgs", pane_key="basement:%wgs", post_screen=screen("rm -rf /tmp/gs1"))
tick(r_gs, 0)
r_gs = make_row("wgs")
woken.clear()
assert tick(r_gs, sp.GRACE) == ["refused 1 safety prompt(s) for wgs"] and r_gs["next"]["asked"] and woken == [None]

# R5.H: asked.json failing to write after one row's refusal never skips the next row
fakes = {}
for nm in ("wh1", "wh2"):
    drive([screen(f"rm -rf /tmp/{nm}")], wid=f"/x/{nm}", pane_key=f"basement:%{nm}")
    fakes[nm] = (dash.waiting_term, greenlight.orca)
cur = ["wh1"]
def by_name_wt(name, done_ok=False, *, wid=None):
    cur[0] = name
    return fakes[name][0](name, done_ok, wid=wid)
dash.waiting_term = by_name_wt
greenlight.orca = lambda *a: fakes[cur[0]][1](*a)
rows_h = [make_row("wh1"), make_row("wh2")]
assert sp.run(rows_h) == []  # first sight of both
orig_forget = greenlight._forget_ask
def broken_forget(r, **k):
    raise OSError("disk full")
greenlight._forget_ask = broken_forget
try:
    clock[0] += sp.GRACE
    assert sp.run([make_row("wh1"), make_row("wh2")]) == ["refused 1 safety prompt(s) for wh1", "refused 1 safety prompt(s) for wh2"]
finally:
    greenlight._forget_ask = orig_forget
# R6.1: an old menu's options never run across a rule or a picker chip, so a picker drawn below a refused prompt
# (its chip and its own "3." line) stays a picker and gets no key
pick = [RULE, "☐ Push", "3. Publish", "Do you want to proceed?", "❯ 1. Yes", "  2. No, discard changes"]
for pre in (old_prompt("rm -rf /tmp/AAA", "1 of 2"), old_prompt("rm -rf /tmp/AAA", "1 of 2")[:-1]):
    assert sp.parse_prompt({"tail": pre + pick}) is None, pre

# R6.2: the queue counter's regex stays linear in long runs of spaces (overlapping quantifiers took over a second here)
import time
wide = [RULE, " Bash command · from the general-purpose agent" + " " * 640 + "2 of 2", "Run shell command", DASHED,
        *["│ x" + " " * 400 + "y" for _ in range(30)], DASHED, "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
t0 = time.perf_counter()
p_w = sp.parse_prompt({"tail": wide})
assert time.perf_counter() - t0 < 0.25 and p_w and p_w.no == "2" and p_w.queue == "2 of 2", (time.perf_counter() - t0, p_w)
print("ok")
