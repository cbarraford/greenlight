"""Prompt templates, per-repo agent picks, Auto-run gates, and MR move-button prompts.

Extracted from dash.py so orchestrate.py and dash.py share a single acyclic source of truth.
"""
import json
import re
import sys

import audit
import ci_intel
import greenlight
import harness
import lifestage
import ws_state
from _gl import state_io
from dashboard_rows import valid_cmd

# Kept as a public name for dashboard callers.
block_of = lifestage.block_of


PROMPTS = greenlight.ROOT / "prompts"  # the defaults everyone starts from: <kind>.md
COMMON = ("mr", "url", "title", "branch", "target", "sha", "rules", "checklist", "scripts_dir")  # rules, checklist: the lifecycle's ## Rules and ## Checklist
KINDS = {"review": ("last_review_sha", "last_review_base"), "threads": ("threads",), "ci": ("failed_jobs", "pipeline_url", "ci_notes"), "conflicts": (),
         "verify": ("goal", "project", "iid")}  # card order is MOVES


def _prompt_stem(repo):
    s = str(repo or "").strip("/")
    parts = s.split("/")
    if not s or any(not p or p.startswith(".") for p in parts):
        raise ValueError(f"bad repo key: {repo!r}")
    return "__".join(parts)


def _repo_lookup_keys(repo, project=None):
    """Lookup keys for per-repo settings, most specific first: qualified project, explicit repo, then bare short name."""
    valid = []
    for raw in (project, repo):
        raw_s = str(raw or "")
        if not raw_s or raw_s.startswith(("/", "~")):
            continue
        s = raw_s.strip("/")
        if not s or any(not p or p.startswith(".") for p in s.split("/")):
            continue
        valid.append(s)
    keys = []
    for s in valid:
        if s not in keys:
            keys.append(s)
    for s in valid:
        short = s.rsplit("/", 1)[-1]
        if short and short not in keys:
            keys.append(short)
    return keys


def own_prompt(repo, kind):
    return greenlight.STATE / "prompts" / _prompt_stem(repo) / f"{kind}.md"  # yours, private to this host


def prompt_of(repo, kind, project=None):
    """(template, yours): ~/.greenlight/prompts/<repo>/<kind>.md, else your per-repo override's prompts.<kind>, else the
    repo main checkout's .greenlight/prompts/<kind>.md / config prompts.<kind> (once approved), else bundled prompts/<kind>.md.
    {default} in yours pulls in the one below it."""
    from _gl import repo_config  # noqa: PLC0415

    proj = project or repo
    d = greenlight.repo_prompt(proj, kind) or (PROMPTS / f"{kind}.md").read_text().strip()
    for key in _repo_lookup_keys(repo, project):
        f = own_prompt(key, kind)
        if f.exists():
            return f.read_text().strip().replace("{default}", d), True
    own_p = (repo_config.override_for(greenlight.repo_main(proj), proj).get("prompts") or {}).get(kind)
    if isinstance(own_p, str) and own_p.strip():
        return own_p.strip().replace("{default}", d), True
    return d, False


def _agents_file(repo):
    return greenlight.STATE / "prompts" / _prompt_stem(repo) / "agents.json"  # {kind: {model, effort}}: the agent each button's prompt runs on


def prompt_agents(repo):
    """Settings › Repositories › Prompts' agent picks for repo: {kind: {"model": id, "effort": level}}, {} when none."""
    try:
        d = json.loads(_agents_file(repo).read_text())
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


MODEL_ID_RE = harness.MODEL_RE  # a model id harness.interactive() takes (it lands on a command line, argv-quoted)


def pick_of(c):
    """(harness, model or None, effort or None) for one saved pick, or None (unset or bad): the default agent runs it."""
    spec = c.get("model") if isinstance(c, dict) else None
    if not isinstance(spec, str) or not MODEL_ID_RE.fullmatch(spec):
        return None
    h, m = harness.route(spec)  # an id naming no harness runs on claude, as the app's routeModel shows it
    if m and not MODEL_ID_RE.fullmatch(m):  # "claude:--flag": the part after the harness can't pose as an option either
        return None
    return harness.canonical(h), m, c.get("effort") if c.get("effort") in harness.EFFORTS else None


def prompt_agent(repo, kind, project=None):
    for key in _repo_lookup_keys(repo, project):
        if pick := pick_of(prompt_agents(key).get(kind)):
            return pick
    return None


def workspace_chain(pick=None):
    agents = greenlight.CONFIG.get("agents") or ["claude"]
    agent, model, effort = pick or (harness.canonical(agents[0]), None, None)
    agent = agent if agent in harness.H else "claude"
    primary = f"{agent}:{model}" if model else agent
    chain = harness.fallback_chain(primary, default=agent, slot="dispatch", agents=agents)
    chain[0] = (agent, model, effort)
    return chain


def launch_choice(chain):
    """Select from an eligible, nonempty chain. Resolve workspace trust separately."""
    ready, _ = harness.order_by_availability(chain)
    return (ready or chain)[0], bool(ready)


def move_launch(r, pick, default=None, order=None, defer_agent=None):
    """Filter verifier candidates for this workspace before checking availability and trust."""
    chain = workspace_chain(pick or ((default, None, None) if default else None))
    if order is not None:  # only Verify supplies an ordered list
        ranks = {name: i for i, name in enumerate(order)}
        ordered = sorted(chain[1:] if pick else chain,
                         key=lambda item: (item[0] == defer_agent, ranks.get(item[0], len(ranks))))
        chain = [chain[0], *ordered] if pick else ordered  # a saved pick leads; after its limit the builder is last
        import fullsend  # noqa: PLC0415
        chain = fullsend.verifier_candidates(r, chain)
        if not chain:
            return "", [], False
    (agent, model, effort), available = launch_choice(chain)
    return agent, harness.interactive_flags(agent, r.get("path"), model, effort), available


def launch_flags(pick):
    """`agent launch`'s --model/--effort for a pick (nothing for an unset part: the harness's own default)."""
    _, m, e = pick or (None, None, None)
    return [*(["--model", m] if m else []), *(["--effort", e] if e else [])]


def _set_prompt_agent(repo, kind, raw):
    """Save (or, with no model, clear) kind's agent pick for repo; an error string when stdin isn't {model, effort}."""
    try:
        o = json.loads(raw or "{}")
    except ValueError:
        return "bad agent pick"
    if not isinstance(o, dict):
        return "bad agent pick"
    stem = _prompt_stem(repo)
    f = _agents_file(stem)
    with state_io.file_lock(f.parent.parent / f".{stem}.agents.lock"):
        d = prompt_agents(stem)
        state_io.set_aside(f)  # damaged, it read as empty
        if o.get("model"):
            if not pick_of(o):
                return "bad model id"
            d[kind] = {"model": o["model"], **({"effort": o["effort"]} if o.get("effort") in harness.EFFORTS else {})}
        else:
            d.pop(kind, None)
        if d:
            _atomic_write(f, json.dumps(d, indent=1))
        else:
            f.unlink(missing_ok=True)
    return None


# Settings › Repositories › Auto-run: kind → (when, [(gate label, what the unattended run may do)]). Merge has no gate: greenlight merges.
AUTO = {
    "ci": ("The pipeline failed on your MR", [("Stop before push", "Stop before pushing and wait for me."),
                                              ("Push the fix", "You have my OK to push once the fix is proven; don't retry jobs.")]),
    "conflicts": ("Your MR has merge conflicts", [("Stop before push", "Stop before pushing and wait for me."),
                                                  ("Force-push", "OK to git push --force-with-lease once resolved and tests pass; if both sides can't hold, stop and ask.")]),
    "threads": ("Your MR has unresolved threads", [("Stop before push", "Stop before pushing and wait for me."),
                                                   ("Push, draft replies", "Push the fixes, but don't post or resolve anything; leave the replies here."),
                                                   ("Push, post & resolve", "Push, post your replies, and resolve only the threads you fixed.")]),
    "verify": ("Your MR needs end-to-end verification", [("Report only", "Run the verification and report what you found; don't push or record a verdict."),
                                                         ("Record verdict", "Run the verification, save its evidence, and record the verdict with greenlight.py verify.")]),
    "review": ("Your review is the next move", [("Draft only", "Don't post anything; leave the findings here."),
                                                ("Post comments", "Post the findings as review comments; never approve.")]),
    "merge": ("greenlight says it can merge now", []),
}
FULL_SEND_AUTO = {"conflicts": 1, "ci": 1, "threads": 2, "verify": 1}  # AUTO's gate per kind for a full-send dispatch: push, post, record
HOLD_RE = re.compile(r"\s*Don't push, post, resolve or retry anything until I say so\.")  # the prompts' own stop, which an auto run lifts
AUTO_HEAD = "This run was started automatically by Greenlight; nobody is watching. "
DEFER = "Skip any step below the note above rules out (it wins over this paragraph):"  # orchestrate.NO_PUSH_LINES says the same
PUSH_RULE = (f" Before any push, run `python3 {greenlight.HERE / 'greenlight.py'} scan --workspace .` to refresh this workspace's goal "
             f"and MR, then `python3 {audit.HERE / 'audit.py'} gate push --execute` from its clean worktree. "
             "The gate audits and pushes the exact commit; use `--target <base branch>` for a nondefault target and do not run a separate git push. "
             f"Before creating a draft PR/MR, put its exact title, body, and target branch in a JSON file outside the worktree and run "
             f"`python3 {audit.HERE / 'audit.py'} gate pr <metadata.json> --execute`; the gate audits and creates it. "
             "Stop and report any block.")


def _atomic_write(path, text):
    state_io.atomic_write_text(path, text)


def autorun():
    """~/.greenlight/autorun.json: {repo: {kind: gate index}}; a kind that's there is on."""
    f = greenlight.STATE / "autorun.json"
    try:
        return json.loads(f.read_text()) if f.exists() else {}
    except (OSError, ValueError):
        return {}


def autorun_for(config, repo, project=None):
    """repo's Auto-run gates: yours from autorun.json (Settings › Repositories › Auto-run, even all off) when you saved
    some, else the repo config's approved automation.autorun (greenlight.repo_autorun), kinds Auto-run knows only."""
    for key in _repo_lookup_keys(repo, project):
        if key in config:
            return config[key]
    if not repo and not project:
        return {}
    try:
        gates = greenlight.repo_autorun(project or repo)
    except Exception:  # noqa: BLE001 - a repo default never blocks a move
        return {}
    return {k: g for k, g in gates.items() if k in AUTO and 0 <= g < max(1, len(AUTO[k][1]))}


def merge_how(cmd):
    """'Squash', 'Rebase' or 'Merge': how greenlight's merge cmd lands it."""
    return next((f[2:].capitalize() for f in cmd if f in ("--squash", "--rebase")), "Merge")


CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def _strip_ctrl(text):
    return CTRL_RE.sub("", text) if isinstance(text, str) else text


def _step_owner(r):
    """Whose move the step is by the scan: a stalled agent makes the row yours (guardrails.mark_stalled), not the step."""
    return r.get("_scan_owner") or (r.get("next") or {}).get("owner")


def _signoff_move(r):
    """Sign-off move for a custom stage waiting on `me` (pre-MR, pre-merge, or post-merge), or None."""
    raw_mr, nxt = r.get("mr"), r["next"] if isinstance(r.get("next"), dict) else {}
    if r.get("_mr_inconclusive") or (raw_mr is not None and not isinstance(raw_mr, dict)) or _step_owner(r) != "me" or not valid_cmd(cmd := nxt.get("cmd")) or "signoff" not in cmd:
        return None
    mr = raw_mr or {}
    greenlight.seed_row_main(r)
    step = nxt.get("step")
    if mr.get("state") == "merged" and step not in greenlight.post_merge(r["project"]):
        return None  # a row from before the lifecycle dropped the step: the next scan says done
    st = next((s for s in greenlight.lifecycle_doc(r["project"])["stages"] if s["key"] == step), None)
    if not st or st["done"] != "signoff":
        return None
    return {"kind": "signoff", "step": step, "run": st["run"]}


def auto_prompt(kind, g, prompt):
    """An unattended run's prompt: the run's head, its Auto-run gate's words and audit.py's brief, then the move's prompt."""
    return f"{AUTO_HEAD}{AUTO[kind][1][g][1]} {audit.brief(kind, g)}".rstrip() + f"\n\n{prompt}"


def _in_full_send(r):
    """The row is in full send (scripts/fullsend.py): read only when Auto-run would mark a move, so most rows skip the file."""
    import fullsend  # noqa: PLC0415 - lazy: only for rows Auto-run would mark
    return fullsend.is_member(r)


def _attach_auto(out, r, mr, mine, on_auto, stuck):
    """Mark moves that Settings › Repositories › Auto-run will run unattended."""
    for m in out:
        if (stuck and m["kind"] != "merge") or m.get("quota"):
            continue  # never auto-retry a stuck stage unattended
        g = on_auto.get(m["kind"]) if m["kind"] not in ("ready", "signoff") and not (m["kind"] == "merge" and len(out) > 1) \
            and (mine or m["kind"] not in ("conflicts", "ci", "threads")) else None  # unattended pushes only to your own branch
        if not (isinstance(g, int) and 0 <= g < max(1, len(AUTO[m["kind"]][1]))):
            continue
        if m["kind"] != "merge":  # the run's own gate, then audit.py's: the contracts before it pushes, the outbound scorer before it posts
            then = "Then:" if g == len(AUTO[m["kind"]][1]) - 1 else DEFER  # a lower gate ("Push, draft replies") rules out steps below it
            body = HOLD_RE.sub("", m["prompt"]).replace("When I say so:", then) if g else m["prompt"]  # gate 0 is "stop before push"
            m["sha"], m["auto"] = mr.get("sha"), auto_prompt(m["kind"], g, body)
            continue
        tag = audit.ident(r, mr)
        v = audit.cached(r.get("path") or "", mr.get("sha") or "", tag)  # an unattended merge waits on the semantic audit of this head
        scoped = r.get("project") and mr.get("iid") and r.get("forge") and mr.get("target_branch")
        valid = audit.fresh(v) and (not scoped or audit.same_target(v, r["project"], mr["iid"], r["forge"], mr["sha"], mr["target_branch"]))
        if valid and v.get("ok"):
            m["sha"], m["auto"] = mr.get("sha"), True
        elif valid:
            m["audit"] = audit.summary(v)  # held: the user was pinged the failed contracts; the card's Merge is still theirs
        elif r.get("path") and mr.get("sha"):
            audit.kick(r["path"], mr["sha"], escalate=True, tag=tag,
                       spec={"target": mr.get("target_branch"), "goal": audit.goal_of(r, mr), "project": r.get("project"),
                             "iid": mr.get("iid"), "forge": r.get("forge"), "name": r.get("name"),
                             "ref": mr.get("ref"), "web_url": mr.get("web_url")})
            m["audit"] = "auditing"


def _ci_notes(r):
    """ci_intel.py's read of the failed jobs, for the Fix CI prompt's {ci_notes}; never breaks the prompt."""
    try:
        return ci_intel.notes_for(r)
    except Exception:  # noqa: BLE001 - an unreadable ledger only drops the notes
        return []


def _failed_job_line(j):
    name, stage, url = j.get("name"), j.get("stage"), j.get("url")
    if not (name or stage or url):
        return ""
    head = f"{name or '?'}{f' ({stage})' if stage else ''}"
    return f"{head}: {url}" if url else head


def prompt_vals(r, ci=False):
    """The {vars} a row's move prompts fill in (COMMON + KINDS). ci: read the CI notes ledger too."""
    mr = r["mr"] if isinstance(r.get("mr"), dict) else {}
    lines = lambda xs: "\n".join(f"- {x}" for x in xs) or None
    greenlight.seed_row_main(r)
    doc = greenlight.lifecycle_doc(r["project"])
    threads = mr["todo_threads"] if isinstance(mr.get("todo_threads"), list) else []
    jobs = mr["failed_jobs"] if isinstance(mr.get("failed_jobs"), list) else []
    return dict(zip(COMMON, (mr.get("ref"), mr.get("web_url"), mr.get("title"), mr.get("source_branch") or r.get("branch"), mr.get("target_branch"), mr.get("sha"),
                             doc["rules"] or None, doc["checklist"] or None, str(greenlight.HERE))),
                last_review_sha=mr.get("reviewed_sha"), last_review_base=mr.get("reviewed_base"), threads=lines(threads), pipeline_url=mr.get("pipeline_url"),
                failed_jobs=lines(s for j in jobs if isinstance(j, dict) and (s := _failed_job_line(j))),
                goal=r.get("goal") or None, project=r["project"], iid=mr.get("iid"), ci_notes=lines(_ci_notes(r)) if ci else None)


def _on_base_remote(text, remote):
    """A prompt template (yours too) for a fork clone: its target is `remote`'s, and a bare `git fetch` gets that one as well."""
    if remote == "origin":
        return text
    text = text.replace("git fetch origin {target}", f"git fetch {remote} {{target}}").replace("origin/{target}", f"{remote}/{{target}}")
    return re.sub(r"\bgit fetch\b(?![ \t]+[\w./-])", f"git fetch --multiple origin {remote}", text)


def filled_prompt(r, kind, vals=None):
    """(text, yours): the row's prompt for kind (prompt_of) with its {vars} filled, the one a card move sends."""
    vals, ok = vals or prompt_vals(r, ci=kind == "ci"), set(COMMON + KINDS[kind])  # first: it seeds the main checkout repo_prompt reads
    text, own = _effective_prompt_of(r["project"].rsplit("/", 1)[-1], kind, r["project"])
    text = _on_base_remote(text, greenlight.ade_common.base_remote_name(r.get("path")))
    text = re.sub(r"\{(\w+)\}", lambda m: str(vals[m[1]] or "none") if m[1] in ok else m[0], text)  # one pass: a title can't fill in
    return _strip_ctrl(text), own


def _auto_gates(r, nxt, repo, on, full_send, autorun_config, *, inconclusive=False):
    goal = r.get("goal") or ""
    says_stop = lambda text: any(rx.search(text) for rx in (greenlight.HOLD_RE, greenlight.PARKED_RE, greenlight.AUTOMATION_RE))  # noqa: E731
    stop_words = says_stop(goal)
    bad_intents = "_intents" in r and not isinstance(r["_intents"], dict)
    intents = r["_intents"] if isinstance(r.get("_intents"), dict) else {}
    held_or_parked = (
        bad_intents
        # full send fixes a PR titled "Hold the connection open": a title the goal copies in is a name, not a hold
        or (greenlight.publish_stop(r, r.get("mr") or {}) if full_send else stop_words)
        or intents.get("is_held") or intents.get("is_parked")
        or nxt.get("owner") == "parked" or "goal says hold" in (nxt.get("action") or "").lower()
    )
    on_auto = {}
    if not held_or_parked and not r.get("_stale_forge") and not inconclusive:
        # Display readers can share preferences for one refresh. Dispatch and membership checks read live state.
        config = _effective_autorun() if autorun_config is None else autorun_config
        # but such a title still keeps Auto-run's own moves, like merge, off
        on_auto = {**({} if stop_words else autorun_for(config, repo, r.get("project"))), **(FULL_SEND_AUTO if full_send else {})}
    if not full_send and any(on[k] for k in FULL_SEND_AUTO if k in on_auto) and _in_full_send(r):
        on_auto = {k: g for k, g in on_auto.items() if k not in FULL_SEND_AUTO}  # the orchestrator drives a member's fixes: two drivers launched twice on one commit; merge and review stay Auto-run's
    return on_auto


def _agent_moves(r, mr, repo, on, card, attempts):
    # Only agent moves need prompt data. Resolving the checkout can spawn git.
    if not any(on.values()):
        return []
    out = []
    vals = prompt_vals(r, ci=on["ci"])
    retry_note = ws_state.retry_context(card or {}, attempts) if attempts else ""
    proj = r.get("project")
    agent_tables = [prompt_agents(k) for k in _repo_lookup_keys(repo, proj)]
    for kind in ("conflicts", "ci", "threads", "verify", "review"):
        if on[kind]:
            text, own = filled_prompt(r, kind, vals)
            if retry_note and "Prior attempt failed" not in text:
                text = f"{text}\n\n{retry_note}"
            pick = next((p for tbl in agent_tables if (p := pick_of(tbl.get(kind)))), None)
            order = None
            if kind == "verify":
                import orchestrate  # noqa: PLC0415
                order = orchestrate.verifier_order(r, card or {}, greenlight.CONFIG.get("agents") or ["claude"])
            builder = orchestrate.last_builder(orchestrate.as_fresh_verifier(r), card or {},
                                               {*harness.H, *(greenlight.CONFIG.get("agents") or [])}) if order else None
            agent, flags, available = move_launch(r, pick, order[0] if order else None, order, harness.canonical(builder))
            if not agent:  # An empty agent would make Basement fall back to the default model.
                continue
            out.append({"kind": kind, "prompt": text, "own": own, "agent": agent, "flags": flags,
                        "repo": repo, "n": len(mr["todo_threads"]) if isinstance(mr.get("todo_threads"), list) else 0, "jobs": lifestage.failed_job_names(mr)})
            if not available:
                out[-1]["quota"] = True
    return out


def moves(r, blk=None, card=None, attempts=None, full_send=False, *, autorun_config=None):
    """Both hover cards' (and the page's) buttons for this row's open MR, most urgent first: conflicts › ci › threads (the MR's fixes) ›
    review (your review is the next move) › merge (greenlight can merge now; never beside a fix) › ready (take it out of
    draft, when that waits on you) › signoff (a custom sign-off stage). None → the card
    shows greenlight's generated next step instead. Each prompt's {vars} filled in. full_send selects FULL_SEND_AUTO for
    the orchestrator and saved CI, conflict and thread fixes launched from Center. Display-only calls leave it off."""
    raw_mr, nxt = r.get("mr"), r["next"] if isinstance(r.get("next"), dict) else {}
    if raw_mr is not None and not isinstance(raw_mr, dict):
        return []
    mr, stale_forge = raw_mr or {}, bool(r.get("_stale_forge"))
    inconclusive = bool(r.get("_mr_inconclusive")) or ("todo_threads" in mr and not isinstance(mr["todo_threads"], list))
    if not mr or mr.get("state") == "merged":
        sm = None if stale_forge or inconclusive else _signoff_move(r)
        return [sm] if sm else []
    if mr.get("state") != "opened":
        return []
    mine, sm = mr.get("role") == "author", None if stale_forge or inconclusive else _signoff_move(r)
    review = _step_owner(r) == "me" and not sm and (nxt.get("step") == "review" or "review it" in nxt.get("action", ""))
    raw_v, base = mr.get("verify"), (r["_base_next"] if isinstance(r.get("_base_next"), dict) else nxt)
    bad_v = bool(r.get("_bad_verify")) or (raw_v is not None and not isinstance(raw_v, dict))
    # verified: a fresh verifier's turn (not while the builder fixes defects); base: step owner before live agent overlay
    on = {"conflicts": mr.get("conflicts"), "ci": mr.get("pipeline") == "failed",
          "threads": mr["todo_threads"] if isinstance(mr.get("todo_threads"), list) else [],  # the fixes: on any MR, yours or a review
          "verify": mine and not bad_v and base.get("step") == "verified" and base.get("owner") == "agent" and (raw_v or {}).get("phase") != "fix",
          "review": review or (block_of(r, blk) or {}).get("reason") == "approval"}
    cmd = raw_cmd if valid_cmd(raw_cmd := nxt.get("cmd"), allow_empty=True) else []
    repo = r["project"].rsplit("/", 1)[-1]
    out = _agent_moves(r, mr, repo, on, card, attempts)
    fix = any(m["kind"] not in ("review", "verify") for m in out)  # conflicts, CI or threads: fix those first
    if not fix and not stale_forge and not inconclusive and nxt.get("step") == "merge" and (cmd[:1] in (["gh"], ["glab"]) or cmd[2:3] == ["checked-merge"]):
        out.append({"kind": "merge", "how": merge_how(cmd), "target": mr.get("target_branch")})
    if not fix and not stale_forge and not inconclusive and nxt.get("step") == "ready" and _step_owner(r) == "me" and cmd[:1] in (["gh"], ["glab"]):
        out.append({"kind": "ready"})
    if not fix and not stale_forge and not inconclusive and sm:
        out.append(sm)
    if out:  # most rows have no button to mark, and a repo's Auto-run default costs stats, plus git for an unknown checkout
        greenlight.seed_row_main(r)
        on_auto = _auto_gates(r, nxt, repo, on, full_send, autorun_config, inconclusive=inconclusive)
        _attach_auto(out, r, mr, mine, on_auto, bool(attempts and attempts.get("stuck")))
    if full_send:
        remote = greenlight.ade_common.base_remote_name(r.get("path"))
        for m in out:
            if m["kind"] == "ci" and isinstance(m.get("auto"), str):
                m["auto"] = full_send_ci(m["auto"], mr.get("source_branch") or r.get("branch") or "the branch", mr.get("target_branch") or "the target", remote)
    return out


FULL_SEND_CI = ("Full send, a failure that isn't this change's (step 3: flaky, infra, or already broken on {target}): don't stop for me. "
                "If {branch} is behind {target} and {target}'s latest pipeline passes the failed job, {merge} in "
                "(rebase onto it instead if this repo's rules say so, it keeps a linear history, or the branch is in a stack), run the "
                "failed job's own check, and push through the gate (after a rebase, with `--force-with-lease`). Otherwise, if it's flaky or infra, retry "
                "only the failed jobs, once (`gh run rerun <run id> --failed`; GitLab: `glab ci retry <job id>`). Once per commit: "
                "if this commit's run was already retried, or {target} fails the same job, stop and say so.")


def full_send_ci(text, branch, target, remote="origin"):
    """A full-send CI fix's unattended brief: the prompt's own 'retry only when I say so' becomes one merge of the target or retry when the
    failure isn't the diff's (a red job nobody may retry otherwise sends every such member back to the user)."""
    for stop in ("don't retry jobs.", "Retry a flaky job only when I say so."):
        text = text.replace(stop, "")
    merge = f"merge {remote}/{target}" if remote == "origin" else f"`git fetch {remote}` and merge {remote}/{target}"
    return f"{text.rstrip()}\n\n{FULL_SEND_CI.format(branch=branch, target=target, merge=merge)}"




def _effective_autorun():
    d = sys.modules.get("dash")
    fn = getattr(d, "autorun", None) if d is not None else None
    return fn() if callable(fn) and fn is not autorun else autorun()


def _effective_prompt_of(repo, kind, project=None):
    d = sys.modules.get("dash")
    fn = getattr(d, "prompt_of", None) if d is not None else None
    return fn(repo, kind, project) if callable(fn) and fn is not prompt_of else prompt_of(repo, kind, project)


def _effective_moves(r, blk=None, card=None, attempts=None, full_send=False):
    d = sys.modules.get("dash")
    fn = getattr(d, "moves", None) if d is not None else None
    if callable(fn) and fn is not moves:
        return fn(r, blk=blk, card=card, attempts=attempts, full_send=full_send)
    return moves(r, blk=blk, card=card, attempts=attempts, full_send=full_send)
