"""Join scan and worktree rows and apply the dashboard's display rules.

These helpers run on private row copies. They never dispatch actions or write
cards. The CLI owns the lifetime of each refresh and gathers its file inputs.
"""
from typing import Any, TypeGuard

import ade_common
import greenlight
import lifestage
import placement
import ws_state


def _same_scanned_screen(scanned, ag, w):
    """True when live `ag` is the same pane the scan read and the worktree hasn't printed since."""
    if not ag or not isinstance(scanned, dict):
        return False
    if scanned.get("pane_key") and ag.get("paneKey") and ag["paneKey"] != scanned["pane_key"]:
        return False
    scanned_at = scanned.get("read_at") if scanned.get("read_at") is not None else scanned.get("out_at")
    return scanned_at is not None and w.get("lastOutputAt") == scanned_at


def _scanned_working(scanned):
    """True when the scan's screen classifier (with confidence >= SURE) read the pane as working."""
    if not isinstance(scanned, dict) or scanned.get("state") != "working":
        return False
    screen = scanned.get("screen")
    if not isinstance(screen, dict) or screen.get("state") != "working":
        return False
    prob = screen.get("prob")
    return prob is None or (isinstance(prob, int | float) and prob >= greenlight.SURE)


def live_state(scanned, ag, w):
    """The live agent's state over the scan's, preserving two unchanged-screen scan readings until the worktree prints:
    (1) a question the scan read (agent_overlay) while only the agent's own background shells keep it "working";
    (2) a "working" screen classification (agent.screen.state) when the fast live listing still reports "done"."""
    s = ag.get("state", scanned.get("state"))
    if s == "done" and any(isinstance(a, dict) and (a.get("state") == "working" or a.get("settling")) for a in (w.get("agents") or ())):
        return "working"
    held = s == "working" and ag.get("shells") and scanned.get("state") == "waiting"
    if held and scanned.get("out_at") is not None and w.get("lastOutputAt") == scanned["out_at"]:
        return "waiting"
    if s == "done" and _scanned_working(scanned) and _same_scanned_screen(scanned, ag, w):
        return "working"
    return s


def live_asking(row_agent, ag):
    """The prompt the live agent is stopped on (ade_basement's `asking`) onto the row's agent; an answered one goes."""
    if ag and ag.get("state") == "waiting" and isinstance(ag.get("asking"), dict):
        row_agent["asking"] = ag["asking"]
    else:
        row_agent.pop("asking", None)


def hold_reply(row_agent, reply, ag):
    """The scan's reply ask (greenlight.reply_ask: a turn that ended on a question for you) onto the row while the live agent
    still sits on that same reply (only its own background shells may run: live_state holds those); it said more since, or
    works again: the ask is gone."""
    if reply and ag and (ag.get("state") == "done" or ag.get("shells")) and reply.get("said_h") == ade_common.said_hash(ag.get("said")):
        row_agent.update(state="waiting", asking=reply)


def held_row(r, reply, ag):
    """r as snapshot() counts it once the scan's reply ask holds (hold_reply: the agent waits on its question). trees()
    keeps its row's agent as the sidebar shows it, but counts the attempts and the advice on this one: a waiting agent's
    newest dispatch is in progress, not failed (stage_attempts), so the Basement card's suggest_key is Center's."""
    if not reply:
        return r
    agent = dict(r["agent"])
    hold_reply(agent, reply, ag)
    return r if agent == r["agent"] else {**r, "agent": agent}


NEXT_SCAN = "Waiting for the next scan"  # the prompt it stopped on is gone, and only a scan knows whose move it is now


def state_of(r, blk=None):
    """(state, why) from greenlight's next step plus the live agent and what I'm blocking."""
    nxt, ag = r["next"], r["agent"]
    if ag["state"] == "waiting":
        is_trust = isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust"
        what = greenlight.prompt_text(ag)
        lead = "agent is waiting on a trust prompt" if is_trust else "agent is waiting on your answer"
        return "needs", f"{lead}: {greenlight._closing_question(what, 200)}" if what else lead
    if r.get("local"):
        return ("done" if nxt["step"] == "done" else "quiet"), nxt["action"]
    if nxt["step"] == "error" or "logged out" in nxt.get("action", ""):
        return "crashed", nxt.get("action", "")
    if b := lifestage.block_of(r, blk):
        return "needs", f"You're blocking: {b['why']}"
    if nxt["owner"] == "done" and (r.get("mr") or {}).get("state") == "merged":
        return "done", "goal reached"  # merged, nothing left: the shelf, not a hex, even while an agent finishes its turn (cleanup waits on it)
    if nxt["owner"] == "ci" and nxt["step"] == "no_conflicts" and ag["state"] != "working":
        return "working", nxt["action"]
    if r.get("_watchdog"):
        return "raised", nxt["action"]
    if ag["state"] == "working":
        return "working", "agent working"
    if nxt["owner"] == "ci":
        return "working", "CI running"
    if nxt["owner"] == "working":
        action = nxt.get("action") or ""
        if "Orca automation" in action or "outside Greenlight" in action:
            return "working", action
        return "queued", NEXT_SCAN
    if nxt.get("action") == NEXT_SCAN:
        return "queued", NEXT_SCAN
    if nxt["owner"] == "me":
        if "out of tokens" in nxt.get("action", ""):
            return "raised", nxt["action"]
        return "raised", "your move"
    if nxt["owner"] in ("greenlight", "agent"):
        if nxt.get("quota_blocked"):
            return "queued", f"{nxt.get('quota_agent') or 'agent'} out of quota; waiting for reset"
        if m := greenlight.OUT_OF_TOKENS_RE.search(nxt.get("action") or ""):
            return "queued", f"{m[1]} out of quota; handing off to {m[2]}"
        return "queued", "greenlight dispatches next"
    if nxt["owner"] == "done":
        return "done", "goal reached"
    if nxt["owner"] in ("parked", "dependency") and nxt.get("action"):
        return "quiet", nxt["action"]  # the step says it in words; "waiting on parked" says nothing
    return "quiet", f"waiting on {nxt['owner']}"


def progress(r, stages=None):
    """(fraction, steps, index). No MR yet sits on step 0 (`mr_open` is implement, push, open the MR); someone else's MR
    has one step, your review; steps after `merge` are the lifecycle's own post-merge ones."""
    if stages is None:
        steps = greenlight.lifecycle(r["project"])[1] if r.get("forge") else []
    else:
        steps = [s["key"] for s in stages]
    step = r["next"]["step"]
    if (r.get("mr") or {}).get("role") == "review" or step == "review":
        steps = ["review"]
    if r["next"]["owner"] == "done" or step == "done":
        return 1.0, steps, len(steps)
    if step in steps:
        i = steps.index(step)
        return i / len(steps), steps, i
    if steps and not r.get("mr") and step in ("freeform", "goal", "automation"):
        i = steps.index("mr_open") if step == "freeform" and "mr_open" in steps else 0
        return i / len(steps), steps, i
    return None, steps, None


def valid_cmd(cmd: Any, *, allow_empty: bool = False) -> TypeGuard[list[str]]:
    """True when `cmd` is a safe argv list of NUL-free strings (with a non-empty program unless allow_empty)."""
    return (isinstance(cmd, list) and (allow_empty or bool(cmd))
            and all(isinstance(x, str) and "\x00" not in x for x in cmd) and (not cmd or bool(cmd[0])))


def _advice_me(r):
    nxt, mr, a = r["next"], r.get("mr") or {}, r["next"].get("action", "")
    raw_cmd = nxt.get("cmd")
    step, cmd = nxt["step"], raw_cmd if valid_cmd(raw_cmd, allow_empty=True) else ()
    if "logged out" in a:
        return "Log the agent back in in its terminal; greenlight re-dispatches once it's back."
    if step == "error":
        return "Usually a forge auth or network blip; the next scan retries. Open the workspace if it sticks."
    if step == "goal":
        return "Give it a goal (the workspace comment), or delete the workspace if it's stale."
    if step == "automation":
        return "Look over what the run left behind, then delete the workspace."
    if step == "review":
        if "re-review" in a:
            return "Read the author's replies, then resolve your threads or follow up."
        return f"CI {mr['pipeline']}, so read the diff, then approve or leave threads for what has to change." \
            if mr.get("pipeline") not in (None, "success") else "Read the diff, then approve or leave threads for what has to change."
    if "signoff" in cmd:
        return f"Once it's true, sign off {step.replace('_', ' ')} in the chat; greenlight records it for this {'MR' if mr else 'branch'}."
    if step == "ready":
        return "If the reason to keep it a draft is gone, take it out of draft; otherwise leave it."
    if step == "milestone":
        return "Pick the release milestone on the MR yourself: two share the latest due date."
    if step == "no_conflicts" and (phase := nxt.get("cascade")):
        return _cascade_advice(phase)
    if step == "merge":
        return _merge_advice(a, mr)
    return None


def _cascade_advice(phase):
    if phase == "cycle":
        return "Break the stacked target-branch cycle by retargeting one MR/PR onto the default branch."
    if phase == "rebase":
        return "Confirm the rebase in chat when you're ready to reset existing human approvals or threads."
    return "Confirm the retarget in chat to point this stacked MR/PR at its new base branch."


def _merge_advice(a, mr):
    if "goal says hold" in a:
        return "Merge from here when the hold is over, or take the hold out of the goal."
    if "nobody else reviews" in a:
        return "Read the diff yourself, then merge from here."
    if "approved and mergeable" in a:
        return "It's approved: merge from here when you're happy with it."
    if "nothing blocks it" in a:
        return "Nothing blocks it: merge from here when you're happy with it."
    if "rebase" in a:
        return "There's no real conflict: say yes to a rebase in the chat and greenlight runs it."
    if "branch protection" in a:
        return "Open the PR and find which protection rule isn't met (a required check or review)."
    if a.startswith("mergeable into"):
        return f"Merge it into {mr.get('target_branch') or 'its base'} yourself, or retarget it at the default branch."
    return "Open the MR to see why the forge won't merge it."


AGENT_ADVICE = {"ci_green": "No agent is on it: run Fix CI.", "no_conflicts": "No agent is on it: run Fix conflicts.",
                "threads": "No agent is on it: run Resolve threads.", "freeform": "No agent is running: start one on the goal."}


def advice(r, attempts=None):
    """One sentence on what to do, when you're the blocker or the step is an agent's and none is on it. None: no rule
    covers it (your own steps, mostly), so `suggest` writes one; "" for pucks that don't get advice at all."""
    nxt, ag = r["next"], r.get("agent") or {}
    if ag.get("state") == "waiting":
        if isinstance(ag.get("asking"), dict) and ag["asking"].get("kind") == "trust":
            return "Confirm or decline the trust prompt in the workspace."
        return "Answer it from here, or open the workspace if it needs more than a reply."
    if attempts and attempts.get("stuck") and ag.get("state") != "working" and not ag.get("any_active"):
        if local := attempts.get("local"):
            return f"A prior attempt left local work ({ws_state.local_summary(local)}) without advancing this stage — inspect the workspace or push before retrying."
        return f"A prior attempt failed without moving this stage ({attempts['reason'].lower()}) — ask Chief or inspect the last run before retrying."
    if r.get("_watchdog"):
        return lifestage.stall_advice(ag.get("state"))
    if nxt["owner"] == "me":
        return _advice_me(r)
    if nxt["owner"] == "agent" and ag.get("state") != "working":  # owner is the scan's; the agent state is live
        return AGENT_ADVICE.get(nxt["step"])
    return ""


def hidden_tree(w, row=None):
    """A scratch checkout (an agent's /tmp scratchpad, a tool's ~/.cache tree) with no goal, agent or MR: listed by git,
    shown nowhere (ade_common.hidden_scratch). row: its scan row, whose MR or goal (a backfill) keeps it. The comment counts
    as the scan reads it: an old "dispatched <date>" status line is no goal (greenlight.goal_with_backfill)."""
    c = (w.get("comment") or "").strip()
    goal = (g if isinstance(g := (row or {}).get("goal"), str) else "") or ("" if greenlight.STATUS_LINE_RE.search(c) else c)
    return ade_common.hidden_scratch(w.get("path"), goal=goal, agents=w.get("agents"),
                                     mr=m if isinstance(m := (row or {}).get("mr"), dict) else None, main=bool(w.get("isMainWorktree")))


def live_rows(rows, live, *, bases=None):
    """Join the scan to the live listing. Drop deleted workspaces and add goal-only
    rows for new workspaces. The ADE repo name groups each window's projects."""
    if bases is None:
        bases = greenlight.base_branches([w for w, _ in live.values()])
    rows = [r for r in (rows if isinstance(rows, list) else ())
            if isinstance(r, dict) and (isinstance(rid := r.get("id"), str) or (isinstance(rid, int) and not isinstance(rid, bool)))
            and rid in live and not greenlight.on_base(live[rid][0], bases) and not hidden_tree(live[rid][0], r)]
    known = {r["id"] for r in rows}
    for wid, (w, ag) in live.items():  # with an agent or a goal
        if wid in known or w.get("isMainWorktree") or w.get("isArchived") or not w.get("branch") or greenlight.on_base(w, bases) \
                or not (w.get("agents") or w.get("comment")) or hidden_tree(w):  # the scan dropped it (scratch_row)
            continue
        rows.append({"id": wid, "name": w["displayName"], "path": w["path"], "project": w.get("repo") or "",
                     "goal": (w.get("comment") or "").strip(), "mr": None,
                     "next": {"step": "freeform", "owner": "parked","action": "no lifecycle: goal only"},
                     "agent": {"state": "none", "type": None, "last": ""}})
    for r in rows:
        w = live[r["id"]][0]
        r["repo"] = w.get("repo") or ""
        if not (isinstance(r.get("path"), str) and r["path"] and isinstance(r.get("name"), str) and r["name"]
                and isinstance(r.get("goal"), str) and (r.get("card") is None or isinstance(r.get("card"), str))):
            if not (isinstance(r.get("path"), str) and r["path"]):  # a corrupt scan row: the live worktree knows where it is
                r["path"] = w["path"]
            if not (isinstance(r.get("name"), str) and r["name"]):
                r["name"] = w.get("displayName") or ""
            if not isinstance(r.get("goal"), str):
                r["goal"] = (w.get("comment") or "").strip()
            if r.get("card") is not None and not isinstance(r.get("card"), str):
                r.pop("card", None)
    return rows


def _repair_nested(r):
    """Repair damaged nested fields on mr/life/agent/next without mutating shared cached dicts."""
    mr = r.get("mr")
    if mr is not None and not isinstance(mr, dict):
        r["mr"], r["_mr_inconclusive"] = None, True
    elif isinstance(mr, dict):
        bad = [k for k, typ in (("verify", dict), ("failed_jobs", list)) if mr.get(k) is not None and not isinstance(mr.get(k), typ)]
        if "todo_threads" in mr and not isinstance(mr["todo_threads"], list):
            bad.append("todo_threads")
        if bad:
            r["mr"] = {k: v for k, v in mr.items() if k not in bad}
            if "todo_threads" in bad:
                r["_mr_inconclusive"] = True
            if "verify" in bad:
                r["_bad_verify"] = True
    for key in ("life", "rebase", "local"):
        if r.get(key) is not None and not isinstance(r.get(key), dict):
            r.pop(key, None)
    if isinstance(life := r.get("life"), dict) and life.get("_was") is not None and not isinstance(life.get("_was"), dict):
        r["life"] = {k: v for k, v in life.items() if k != "_was"}


def _repair_row(r):
    """Repair damaged or missing fields on a scan row (cold path for corrupt/partial last.json rows)."""
    for key in ("project", "path", "goal"):
        if not isinstance(r.get(key), str):
            r[key] = ""  # progress(), moves() and the sign-off move read r["project"] once a row has a forge or an MR
    if r.get("card") is not None and not isinstance(r.get("card"), str):
        r.pop("card", None)
    _repair_nested(r)
    ag = r.get("agent")
    r["agent"] = dict(ag) if isinstance(ag, dict) else {"state": "none", "type": None, "last": ""}
    if not isinstance(r["agent"].get("state"), str) or not r["agent"]["state"]:
        r["agent"]["state"] = "none"
    r["agent"].setdefault("type", None)
    if not isinstance(r["agent"].get("last"), str):
        r["agent"]["last"] = ""
    if r["agent"].get("screen") is not None and not isinstance(r["agent"].get("screen"), dict):
        r["agent"].pop("screen", None)
    nx = r.get("next")
    r["next"] = dict(nx) if isinstance(nx, dict) else {"step": "freeform", "owner": "parked", "action": ""}
    if not isinstance(r["next"].get("step"), str) or not r["next"]["step"]:
        r["next"]["step"] = "freeform"
    if not isinstance(r["next"].get("owner"), str) or not r["next"]["owner"]:
        r["next"]["owner"] = "parked"
    if not isinstance(r["next"].get("action"), str):
        r["next"]["action"] = ""
    cmd = r["next"].get("cmd")
    if cmd is not None and not valid_cmd(cmd, allow_empty=True):
        r["next"].pop("cmd", None)
    return r


def _normalize_row(r):
    """Ensure a scan row's nested fields have safe shapes (handles corrupt/partial last.json rows)."""
    ag, nx, mr, card, life = r.get("agent"), r.get("next"), r.get("mr"), r.get("card"), r.get("life")
    if (isinstance(r.get("project"), str) and isinstance(r.get("path"), str) and isinstance(r.get("goal"), str) and (card is None or isinstance(card, str))
            and (mr is None or (isinstance(mr, dict) and (mr.get("verify") is None or isinstance(mr.get("verify"), dict)) and (mr.get("failed_jobs") is None or isinstance(mr.get("failed_jobs"), list)) and ("todo_threads" not in mr or isinstance(mr["todo_threads"], list))))
            and (life is None or (isinstance(life, dict) and (life.get("_was") is None or isinstance(life.get("_was"), dict)))) and (r.get("rebase") is None or isinstance(r.get("rebase"), dict)) and (r.get("local") is None or isinstance(r.get("local"), dict))
            and isinstance(ag, dict) and isinstance(ag.get("state"), str) and ag["state"] and "type" in ag and isinstance(ag.get("last"), str) and (ag.get("screen") is None or isinstance(ag.get("screen"), dict))
            and isinstance(nx, dict) and isinstance(nx.get("step"), str) and nx["step"] and isinstance(nx.get("owner"), str) and nx["owner"] and isinstance(nx.get("action"), str) and ((cmd := nx.get("cmd")) is None or valid_cmd(cmd, allow_empty=True))):
        return r
    return _repair_row(r)


def parked_by_hand(w, r):
    """A "(parked)" in the live goal (not last.json's: a park from the dock shows before the next scan)."""
    return bool(greenlight.PARKED_RE.search(w.get("comment") or "") and (r.get("mr") or {}).get("state") not in ("merged", "closed"))


def auto_parked(r, card):
    """Parked while it waits (on another MR, or a pause in its goal), back on the floor when the wait ends. Never one
    that needs you: an agent waiting at a prompt or a steward drift pause stays out where you can see it."""
    nxt = r.get("next") or {}
    if (r.get("agent") or {}).get("state") == "waiting" or card.get("steward_drift"):
        return False
    return bool(nxt.get("auto") or nxt.get("owner") == "dependency")


def scanned_reply(agent):
    asking = agent.get("asking")
    return asking if isinstance(asking, dict) and asking.get("kind") == "reply" else None


def update_agent(r, w, ag, now, full):
    """Center keeps the live message and any unanswered question. Detail pages need more than the stream tail."""
    agent = r["agent"]
    reply = scanned_reply(agent)
    scanned_ask, scanned_menu = agent.get("asking"), agent.get("menu_h")
    scanned_rate_limited = (
        isinstance(scr := agent.get("screen"), dict) and scr.get("state") == "rate_limited"
        and bool((r.get("next") or {}).get("quota_agent"))
    )
    if ag:
        state = live_state(agent, ag, w)
        scanned_at = agent.get("read_at") if agent.get("read_at") is not None else agent.get("out_at")
        if (scanned_rate_limited and state == "waiting"
                and (not agent.get("pane_key") or ag.get("paneKey") == agent.get("pane_key"))
                and scanned_at is not None and w.get("lastOutputAt") == scanned_at):
            state = "done"  # same exhausted pane whose menu native inventory still calls waiting
        raw_last = ag.get("lastAssistantMessage") or ag.get("said") or agent["last"] or ""
        from_live = bool(ag.get("lastAssistantMessage") or ag.get("said"))
        waiting_reply = bool(
            reply and (ag.get("state") == "done" or ag.get("shells"))
            and reply.get("said_h") == ade_common.said_hash(ag.get("said"))
        )
        # Keep the full opening of any waiting agent's message so no surface cuts mid-sentence or drops context.
        keep_full = full or state == "waiting" or waiting_reply
        last_text = raw_last if keep_full else raw_last[-400:]
        truncated = (not keep_full and len(raw_last) > 400) or (not from_live and bool(agent.get("last_truncated")))
        agent.update(state=state, type=greenlight.canonical_agent(ag.get("agentType")) or agent["type"],
                     last=last_text,
                     task=(ag.get("taskTitle") or ag.get("prompt") or "")[:160], tool=ag.get("toolName") or "",
                     input=(ag.get("toolInput") or "")[:160], since=ag.get("stateStartedAt"), run_since=ag.get("runStartedAt"))
        if truncated:
            agent["last_truncated"] = True
        else:
            agent.pop("last_truncated", None)
    elif isinstance(w.get("agents"), list):
        agent.update(state="none", since=None, run_since=None)
    live_list = [a for a in (w.get("agents") or ()) if isinstance(a, dict)]
    active_panes = sum(1 for a in live_list if a.get("state") in ("working", "waiting") or a.get("settling"))
    if active_panes > 0:
        agent["active_panes"] = active_panes
        agent["any_active"] = True
    else:
        agent.pop("active_panes", None)
        agent.pop("any_active", None)
    if (ag and ag.get("settling")) or any(a.get("settling") for a in live_list):
        agent["settling"] = True
    else:
        agent.pop("settling", None)
    if scanned_rate_limited and agent.get("state") == "done":
        agent.pop("asking", None)
    else:
        live_asking(agent, ag)
    if ag and ag.get("menu_h"):
        agent["menu_h"] = ag["menu_h"]
    else:
        agent.pop("menu_h", None)
    hold_reply(agent, reply, ag)
    nxt = r["next"]
    answered = w.get("answered") and agent.get("state") != "waiting"  # ping_answered: proved, whatever the scan could name
    if ((answered or (scanned_ask, scanned_menu) != (agent.get("asking"), agent.get("menu_h"))) and nxt.get("owner") == "me"
            and (nxt.get("action") or "").startswith("agent is waiting")):
        waiting = agent.get("state") == "waiting"  # else the prompt was answered: whose move it is now is the next scan's
        r["next"] = {**nxt, "action": greenlight.waiting_action(agent) if waiting else NEXT_SCAN,
                     "owner": "me" if waiting else "greenlight"}
    agent["idle_h"] = w.get("lastOutputAt") and round((now - w["lastOutputAt"]) / 3.6e6, 1)
    agent["last_output_at"] = w.get("lastOutputAt")


def live_stage(row, life, blocks):
    agent = row["agent"]
    logged_out = "logged out" in row["next"].get("action", "")
    return lifestage.now(life, agent["state"], logged_out, lifestage.block_of(row, blocks), agent.get("asking"),
                         stalled=bool(row.get("_watchdog")))


class WorkspaceHosts:
    """Resolve placement once per repository and main checkout in the live listing."""

    def __init__(self, live):
        self.machines = placement.machines()
        self.expected = placement.expected(self.machines)
        self.targets: dict[tuple[str, str], str] = {}
        self.main_paths: dict[str, str] = {}
        for w, _ in live.values():
            if w.get("isMainWorktree") and (p := w.get("path")) and (repo := w.get("repo")):
                self.main_paths[repo] = p
                self.main_paths.setdefault(repo.rsplit("/", 1)[-1], p)

    def misplaced(self, row, w, doc=None):
        repo = row.get("project") or w.get("repo") or ""
        main = self.main_paths
        path = main.get(w.get("repo") or "") or main.get(repo) or main.get(repo.rsplit("/", 1)[-1]) or ""
        key = (repo, path)
        if repo and key not in self.targets:
            opts = greenlight.lifecycle_opts_from_doc(repo, doc) if doc is not None else None
            self.targets[key] = greenlight.resolve_repo_host(repo, path=path or None, opts=opts, check_mac=False)["target"]
        return placement.is_misplaced(w, self.machines, self.expected, repo_target=self.targets.get(key, "server"))
