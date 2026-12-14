import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import tempfile; os.environ["GREENLIGHT_HOME"] = tempfile.mkdtemp()  # before greenlight: never the real ~/.greenlight
import ade_common
import dash
import fullsend
import greenlight
import harness
import safety_prompts as sp
import ws_state

RULE, DASHED = "─" * 160, "╌" * 160


def screen(cmd='mkdir -p /tmp/v622 && cd /tmp/v622 && cat > cmd.sh <<\'EOF\'', n="2 of 2"):
    """The screen a full-send agent sat on for 9 h (2026-12-13): a subagent's Bash command caught by Claude Code's own rm
    check under bypassPermissions, as the pane drew it."""
    return ["● Both refuters are running. I'll wait for their verdicts.", "✻ Waiting for 2 background agents to finish", RULE,
            f" Bash command · from the general-purpose agent                                       ctrl+x r to report unwanted prompt · {n}",
            "Run shell command", DASHED, f"│ {cmd}", "│ e=$(mktemp) || exit 1; trap 'rm -f \"$e\"' EXIT; rc=0", "│ EOF", DASHED,
            " This shell -c script runs rm and could not be checked", "Do you want to proceed?", "❯ 1. Yes", " 2. No",
            "tab to amend · ctrl+x ctrl+k twice to stop background agents · esc to cancel"]


PICKER = ["☐ Push", "", "Do you want to proceed with the push?", "", "❯ 1. Yes, push it", "  2. No, keep it local", "  3. Type something.",
          "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]

assert ade_common.prompt_ask(screen())["kind"] == "permission" and dash.menu(screen()) == [("1", "Yes"), ("2", "No")]
assert sp.safety_ask({"tail": PICKER}) is None  # an AskUserQuestion with the same words is a question for you
assert sp.safety_ask({"tail": screen(), "draft": "wait, "}) is None  # your unsent text: hands off
ask = sp.safety_ask({"tail": screen()})
assert sp.prompt_h(ask, screen(n="1 of 4")) == sp.prompt_h(ask, screen(n="3 of 4")) != sp.prompt_h(ask, screen("rm -rf /tmp/x"))

clock = [1_000_000.0]
sp.time.time = lambda: clock[0]
sp.time.sleep = lambda s: None
fullsend.is_member = lambda r: True
harness.conf = lambda name: {"bypass": True}
woken, sent = [], []
fullsend.wake = lambda r, at=None, **k: woken.append(at)
row = lambda name="ws", created=1: {"name": name, "card": name, "path": "/x/" + name, "next": {"step": "reviewed", "owner": "me"},
                                    "agent": {"state": "waiting", "type": "claude", "created": created}}


def drive(screens):
    """The agent's terminal on a queue of screens; a key sent pops one. Only orca is stubbed: the real menu reading runs."""
    queue = list(screens)
    dash.waiting_term = lambda name, done_ok=False: ({}, {"state": "waiting"}, "term-1", {"tail": queue[0]}) if queue else "not waiting"
    greenlight.orca = lambda *a: (sent.append(a), queue.pop(0))[0]
    sent.clear()


def tick(r, wait=0):
    clock[0] += wait
    return sp.run([r])


# first sight: GRACE to answer it yourself; the row is off your queue this tick and the tick wakes for then
drive([screen()])
r = row()
assert tick(r) == [] and not sent and r["next"]["asked"] and woken[-1] == clock[0] + sp.GRACE
# GRACE later: a queue of three from parallel subagents goes in one pass, each with its "No" key, as full send's answer
drive([screen(), screen("rm -rf /tmp/a1", "2 of 3"), screen("rm -rf /tmp/a2", "3 of 3")])
r = row()
assert tick(r, sp.GRACE) == ["refused 3 safety prompt(s) for ws"], sent
assert sent == [("terminal", "send", "--terminal", "term-1", "--text", "2")] * 3
assert r["agent"]["state"] == "working" and r["next"]["owner"] == "working"
hist = greenlight.history_file("ws").read_text()
assert hist.count("full send refused a Claude Code safety prompt") == 3 and "you answered" not in hist

# loop guard: the same command again is yours, and so is every later prompt of that agent session, however long after
drive([screen("rm -rf /tmp/a1")])
r = row()
assert tick(r, 30) == [] and not sent and r["next"]["owner"] == "me" and not r["next"].get("asked")
card = ws_state.load("ws")
assert any("same command again" in a["summary"] for a in card["activity"])
for later in (sp.GRACE, 24 * 3600):
    drive([screen(f"rm -rf /tmp/new{later}")])
    assert tick(row(), later) == [] and not sent, later  # sticky: not a rate limit that refills
assert sum("left for you" in a["summary"] for a in ws_state.load("ws")["activity"]) == 1  # told once
# a new dispatch is a new session: its prompts are refused again
drive([screen("rm -rf /tmp/a1")])
assert tick(row(created=2), 0) == [] and not sent  # first sight in the new session: grace
assert tick(row(created=2), sp.GRACE) == ["refused 1 safety prompt(s) for ws"]

# a stream of new commands: MAX_DENIES refused, then the session is yours
drive([screen(f"rm -rf /tmp/b{i}") for i in range(10)])
tick(row("w2"), 0)
assert tick(row("w2"), sp.GRACE) and len(sent) == sp.MAX_DENIES, len(sent)
assert any("refused for this agent already" in a["summary"] for a in ws_state.load("w2")["activity"])

# only a waiting full-send bypass Claude agent, never a question
drive([screen("rm -rf /tmp/d")])
for r, conf, member in ((row("w4"), {}, True), (row("w4"), {"bypass": True}, False),
                        ({**row("w4"), "agent": {"state": "waiting", "type": "codex"}}, {"bypass": True}, True),
                        ({**row("w4"), "agent": {"state": "waiting", "type": "claude", "asking": {"kind": "question"}}}, {"bypass": True}, True)):
    harness.conf, fullsend.is_member = (lambda name, c=conf: c), (lambda x, m=member: m)
    assert tick(r, sp.GRACE) == [] and not sent
harness.conf, fullsend.is_member = (lambda name: {"bypass": True}), (lambda x: True)
drive([PICKER])
assert tick(row("w5"), sp.GRACE) == [] and not sent and tick(row("w5"), sp.GRACE) == [] and not sent
print("ok")
