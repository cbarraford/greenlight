#!/usr/bin/env python3
"""dash: live data for the Greenlight left pane (app/dashboard.html).

    dash.py snapshot          one JSON line: every workspace as a puck
    dash.py stream [secs] [--trees]  a snapshot every `secs` (default 10); records state changes as history. --trees: each
                              also carries the Basement's `dash.py trees` payload as `basement` (the app's one feed)
    dash.py page <ws> [--fresh] [--quick] [--model M] [--effort E]  one JSON line: facts + an AI-designed layout for that
                              workspace's page. --quick: fast open from cached/local facts (no fleet scan, live forge call,
                              or model wait); a layout due for a redesign comes as cached with stale: true (ask again without
                              --quick for live forge facts and the new layout)
    dash.py suggest <ws> [--model M] [--effort E]  one JSON line: the next prompt to give an agent there (the console drawer, the
                                                    hover card's button); cached per state, and snapshots carry it as `suggestion`
    dash.py run <ws> [--path P] < prompt            launch an agent in that workspace with the prompt on stdin
    dash.py run <ws> [--path P] --kind K --saved [--unattended] [< extra]  the same with K's saved prompt (review|threads|ci|conflicts|verify:
                                                    yours, the repo's, else the bundled one, filled for its open MR, on its saved agent pick),
                                                    extra text appended; --unattended: under your Auto-run gate, as orchestrate.py sends it
    dash.py transcript <ws> [--before CURSOR]       one JSON line: the agents' conversation there, newest page first (the agent card's All output)
    dash.py logextras <ws>                          one JSON line: All output's extras: the sessions' tokens and estimated cost
                                                    (log_view.usage), and the files the branch touched (tree diff branch, else head)
    dash.py logshare <ws> [--req N] < text          one JSON line: {text, removed}: the log text with private details taken out
    dash.py board [--all] [--quick]                 the chat's BOARD: each unfinished workspace's step, owner and next move;
                                                    in a chat window only that window's (GREENLIGHT_ONLY), --all every one
                                                    --quick reuses a recent worktree sample and prints its time
    dash.py forge [<owner/repo> | --all]            the user's open MRs/PRs, reviews and issues (in a chat window only its
                                                    projects', --all every one), or everything open in one repo
    dash.py trees                                   one JSON line: every native Worktrunk workspace, for the terminal's sidebar
                                                    (and `usage`, the footer's plan meters: usage.py)
    dash.py stats [--since 7d|30d]                  one JSON line: the Stats sheet (diag.py bench, with this machine's repo names)
    dash.py turn <mc-session>                       one JSON line: how a Basement pane's agent ended its turn (ade_common.agent_state)
    dash.py tree info|rm|goal|cfg|merge|new|diff|feedback|hold <path> [--force]  the sidebar's workspace menu: git facts and listening ports; remove
                                                    the worktree (refuses a dirty, unpushed or pinned one without --force; stdin: the
                                                    teardown to run); set the goal (stdin); write the main checkout's .greenlight.json
                                                    (stdin); a new worktree of path's repo (stdin {name, base, goal, agent, setup, answers, force}: a goal preflight finds ambiguous
                                                    answers {paused, questions}; send answers {id: text}, or force: true to start anyway);
                                                    the diff (stdin: head | branch); feedback: the Diff's review notes (stdin) to the
                                                    agent's live pane, else a new agent; hold: a merge hold in the goal (stdin: on | off);
                                                    merge: greenlight's own merge (stdin: the MR it was confirmed for, as JSON; refused if that moved)
    dash.py tree back /center < look|seen           what changed since you were last at Center (brief.coming_back); seen: that is now
    dash.py ask <ws> [--model M] [--effort E]       one JSON line: the waiting agent's question and the answers to offer
                                                    (a "done" agent: its last message in full, for a chat's reply); --write: a Full
                                                    send workspace that needs you gets Greenlight's question written
    dash.py answer <ws> [--chat] [--pick] < text    answer the waiting agent (a menu choice number, or a reply + Enter);
                                                    --chat: talk its question over ("Chat about this"), also once it replied ("done")
    dash.py park <ws> on|off                        add or drop "(parked)" on that workspace's goal (the left dock)
    dash.py fullsend on|off <ws>                    hand a workspace to Chief (full send) or give it back (scripts/fullsend.py)
    dash.py fullsend config [--model M] [--effort E]  the full-send model, as JSON (Settings › Automation)
    dash.py task repos -                            one JSON line: Orca's repos with a GitHub/GitLab remote (Settings)

Pucks join ~/.greenlight/last.json (lifecycle, MR, next step from greenlight.py scan, refreshed by every greenlight run; the interval is in Greenlight Settings → Dashboard)
with live native workspace state (`ade_basement.worktrees()`, agent state, seconds old). Never calls GitLab for the overview.
Page layouts come from the configured LLM (harness.ask) picking widgets out of CATALOG; the page renders only known
widgets, so a bad layout degrades to fewer cards, never to executed output.
"""

import contextlib
import importlib
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dash_rpc.admin import fullsend_op as fullsend_op
    from dash_rpc.transcripts import last_said as last_said
    from dash_rpc.trees import _live_goal_guard as _live_goal_guard

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import _gl  # noqa: E402, F401 - first: it stops an old python3 with a reason the app can show
from dash_rpc.source import (  # noqa: E402
    HIST_RE,
    NAME_RE,
    SESSION_RE,
    TASK_ID_RE,
    TREE_PATH_RE,
    DashDataSource,
    resolve as _resolve,
    valid_tree_path,
)

_TREE_OPS = frozenset({
    "info", "rm", "goal", "cfg", "merge", "auto-merge", "ready", "signoff", "new",
    "diff", "attempt", "reset-attempts", "preview", "feedback", "hold", "tell", "back",
})

_EXPORTS: dict[str, str] = {
    # dash_rpc.source
    "safe": "dash_rpc.source",
    "clear_caches": "dash_rpc.source",
    "_stat_key": "dash_rpc.source",
    "_clone_last_json": "dash_rpc.source",
    "_load_last_json": "dash_rpc.source",
    "_read_cached_json_file": "dash_rpc.source",
    "_scanned_row_for": "dash_rpc.source",
    "_CACHE_LOCK": "dash_rpc.source",
    "_LAST_JSON_CACHE": "dash_rpc.source",
    "_JSON_FILE_CACHE": "dash_rpc.source",
    "_CACHE_MAX": "dash_rpc.source",
    # dash_rpc.turn
    "turn": "dash_rpc.turn",
    # dash_rpc.transcripts
    "_AGY_ARG_KEYS": "dash_rpc.transcripts",
    "RECENT": "dash_rpc.transcripts",
    "_agy_home": "dash_rpc.transcripts",
    "_agy_transcript_path": "dash_rpc.transcripts",
    "_claude_entries_ts": "dash_rpc.transcripts",
    "_claude_entries": "dash_rpc.transcripts",
    "_codex_entries_ts": "dash_rpc.transcripts",
    "_codex_entries": "dash_rpc.transcripts",
    "_agy_entries_ts": "dash_rpc.transcripts",
    "_agy_entries": "dash_rpc.transcripts",
    "_agy_transcript_files": "dash_rpc.transcripts",
    "_transcript_stem": "dash_rpc.transcripts",
    "_ORIG_CLAUDE_ENTRIES": "dash_rpc.transcripts",
    "_ORIG_CODEX_ENTRIES": "dash_rpc.transcripts",
    "_ORIG_AGY_ENTRIES": "dash_rpc.transcripts",
    "_entries_with_ts": "dash_rpc.transcripts",
    "_entry_dict": "dash_rpc.transcripts",
    "transcript_files": "dash_rpc.transcripts",
    "last_said": "dash_rpc.transcripts",
    "_agent_pane_sessions": "dash_rpc.transcripts",
    "_pane_transcript": "dash_rpc.transcripts",
    "transcript": "dash_rpc.transcripts",
    "_ws_path": "dash_rpc.transcripts",
    "log_extras": "dash_rpc.transcripts",
    # dash_rpc.admin
    "MEMORY": "dash_rpc.admin",
    "STATS_WINDOWS": "dash_rpc.admin",
    "oops": "dash_rpc.admin",
    "usage_reset": "dash_rpc.admin",
    "repos": "dash_rpc.admin",
    "preflight": "dash_rpc.admin",
    "paused": "dash_rpc.admin",
    "_ade_name": "dash_rpc.admin",
    "task": "dash_rpc.admin",
    "_lifecycle_key": "dash_rpc.admin",
    "_repo_main_paths": "dash_rpc.admin",
    "_find_repo_path": "dash_rpc.admin",
    "_bundled_lifecycle_opts": "dash_rpc.admin",
    "repo_hosts": "dash_rpc.admin",
    "_set_repo_host": "dash_rpc.admin",
    "import_op": "dash_rpc.admin",
    "_purge_repo_config": "dash_rpc.admin",
    "_repo_still_in_ade": "dash_rpc.admin",
    "_parse_remove_request": "dash_rpc.admin",
    "_remove_repo": "dash_rpc.admin",
    "settings": "dash_rpc.admin",
    "steward_op": "dash_rpc.admin",
    "_full_send_conf": "dash_rpc.admin",
    "_max_concurrent_agents": "dash_rpc.admin",
    "_full_send_fields": "dash_rpc.admin",
    "fullsend_op": "dash_rpc.admin",
    "_toggle_fullsend": "dash_rpc.admin",
    "_repo_names": "dash_rpc.admin",
    "stats": "dash_rpc.admin",
    # dash_rpc.page_design
    "STATES": "dash_rpc.page_design",
    "CATALOG": "dash_rpc.page_design",
    "TONES": "dash_rpc.page_design",
    "TILES": "dash_rpc.page_design",
    "WIDE": "dash_rpc.page_design",
    "PAGE_V": "dash_rpc.page_design",
    "SUGGEST_PUCK": "dash_rpc.page_design",
    "SUGGEST_LIFE": "dash_rpc.page_design",
    "SUGGEST_MR": "dash_rpc.page_design",
    "SUGGEST_VERIFY": "dash_rpc.page_design",
    "SUGGEST_FACTS_MAX": "dash_rpc.page_design",
    "SIG_FIELDS": "dash_rpc.page_design",
    "PAGE_FIELDS": "dash_rpc.page_design",
    "_PAGE_OF_SIG": "dash_rpc.page_design",
    "PAGE_LOCK_WAIT": "dash_rpc.page_design",
    "record": "dash_rpc.page_design",
    "history": "dash_rpc.page_design",
    "git_facts": "dash_rpc.page_design",
    "mr_facts": "dash_rpc.page_design",
    "_failed_approaches": "dash_rpc.page_design",
    "facts": "dash_rpc.page_design",
    "design": "dash_rpc.page_design",
    "ask": "dash_rpc.page_design",
    "suggest": "dash_rpc.page_design",
    "suggest_prompt": "dash_rpc.page_design",
    "_clip": "dash_rpc.page_design",
    "suggest_puck": "dash_rpc.page_design",
    "suggest_extras": "dash_rpc.page_design",
    "suggest_facts": "dash_rpc.page_design",
    "cached_suggest": "dash_rpc.page_design",
    "fresh_suggest": "dash_rpc.page_design",
    "usable_suggest": "dash_rpc.page_design",
    "suggest_key": "dash_rpc.page_design",
    "suggestion_fields": "dash_rpc.page_design",
    "_stale_candidates": "dash_rpc.page_design",
    "_clear_suggest_cache": "dash_rpc.page_design",
    "split_advice": "dash_rpc.page_design",
    "split_label": "dash_rpc.page_design",
    "validate": "dash_rpc.page_design",
    "sig_parts": "dash_rpc.page_design",
    "_digest": "dash_rpc.page_design",
    "sig": "dash_rpc.page_design",
    "page_parts": "dash_rpc.page_design",
    "page_key": "dash_rpc.page_design",
    "page_sigs": "dash_rpc.page_design",
    "cached_page": "dash_rpc.page_design",
    "_cached_parts": "dash_rpc.page_design",
    "_legacy_hit": "dash_rpc.page_design",
    "page_change": "dash_rpc.page_design",
    "_page_lock": "dash_rpc.page_design",
    "_hold_signal": "dash_rpc.page_design",
    "_outlive_cancel": "dash_rpc.page_design",
    "_redesign": "dash_rpc.page_design",
    "page": "dash_rpc.page_design",
    # dash_rpc.pane_ask
    "MENU_RE": "dash_rpc.pane_ask",
    "MENU_KEY_RE": "dash_rpc.pane_ask",
    "KEY_HINT_RE": "dash_rpc.pane_ask",
    "TYPE_RE": "dash_rpc.pane_ask",
    "CHAT_RE": "dash_rpc.pane_ask",
    "_PICKER_FOOT_PREFIXES": "dash_rpc.pane_ask",
    "PENDING_TAIL": "dash_rpc.pane_ask",
    "TABS_RE": "dash_rpc.pane_ask",
    "_on_screen": "dash_rpc.pane_ask",
    "_waiting_term_fast_native": "dash_rpc.pane_ask",
    "waiting_term": "dash_rpc.pane_ask",
    "menu": "dash_rpc.pane_ask",
    "rule_width": "dash_rpc.pane_ask",
    "is_rule": "dash_rpc.pane_ask",
    "wraps": "dash_rpc.pane_ask",
    "chat_key": "dash_rpc.pane_ask",
    "picker": "dash_rpc.pane_ask",
    "_live_ask": "dash_rpc.pane_ask",
    "_hooks_key": "dash_rpc.pane_ask",
    "ask_user": "dash_rpc.pane_ask",
    "_tail_lines": "dash_rpc.pane_ask",
    "_claude_pending_questions": "dash_rpc.pane_ask",
    "_agy_pending_questions": "dash_rpc.pane_ask",
    "_codex_pending_questions": "dash_rpc.pane_ask",
    "_transcript_id": "dash_rpc.pane_ask",
    "pending_questions": "dash_rpc.pane_ask",
    "_workspace_questions": "dash_rpc.pane_ask",
    "_same_text": "dash_rpc.pane_ask",
    "_agy_live": "dash_rpc.pane_ask",
    "_agy_sheet": "dash_rpc.pane_ask",
    "_codex_rows": "dash_rpc.pane_ask",
    "_codex_labels": "dash_rpc.pane_ask",
    "_pane_chrome_line": "dash_rpc.pane_ask",
    "_pane_composer_line": "dash_rpc.pane_ask",
    "_pane_turn_boundary": "dash_rpc.pane_ask",
    "_strip_pane_picker": "dash_rpc.pane_ask",
    "_pane_question": "dash_rpc.pane_ask",
    "_picker_closed": "dash_rpc.pane_ask",
    "_tail": "dash_rpc.pane_ask",
    "_turn_ended": "dash_rpc.pane_ask",
    "_tab_bar": "dash_rpc.pane_ask",
    "_answered_tabs": "dash_rpc.pane_ask",
    "clean_batch": "dash_rpc.pane_ask",
    "_batch_value": "dash_rpc.pane_ask",
    "batch_text": "dash_rpc.pane_ask",
    "_press_picker": "dash_rpc.pane_ask",
    "_agy_wait": "dash_rpc.pane_ask",
    "_agy_one": "dash_rpc.pane_ask",
    "_agy_press": "dash_rpc.pane_ask",
    "_agy_answer": "dash_rpc.pane_ask",
    "answer_batch": "dash_rpc.pane_ask",
    "_note_answer": "dash_rpc.pane_ask",
    "_batch_options": "dash_rpc.pane_ask",
    "_picked_labels": "dash_rpc.pane_ask",
    "_record_batch": "dash_rpc.pane_ask",
    "_special_answer": "dash_rpc.pane_ask",
    "_answer_menu": "dash_rpc.pane_ask",
    "_record_choice": "dash_rpc.pane_ask",
    "answer": "dash_rpc.pane_ask",
    # dash_rpc.run_ops
    "park": "dash_rpc.run_ops",
    "_saved_prompt": "dash_rpc.run_ops",
    "_attempt_step": "dash_rpc.run_ops",
    "verify_sig": "dash_rpc.run_ops",
    "_check_saved_fix": "dash_rpc.run_ops",
    "_run_trust_result": "dash_rpc.run_ops",
    "_active_pane_error": "dash_rpc.run_ops",
    "_prepare_run": "dash_rpc.run_ops",
    "run": "dash_rpc.run_ops",
    "fresh_order": "dash_rpc.run_ops",
    "fresh_candidate": "dash_rpc.run_ops",
    "run_fresh": "dash_rpc.run_ops",
    "tree_attempt": "dash_rpc.run_ops",
    "tree_reset_attempts": "dash_rpc.run_ops",
    # dash_rpc.trees
    "_UPSTREAM_SHA_CACHE": "dash_rpc.trees",
    "_LAST_PANE_STATES": "dash_rpc.trees",
    "CFG": "dash_rpc.trees",
    "BRANCH_RE": "dash_rpc.trees",
    "DIFF_CAP": "dash_rpc.trees",
    "FEEDBACK_MAX": "dash_rpc.trees",
    "ANSI_RE": "dash_rpc.trees",
    "_live_goal_guard": "dash_rpc.trees",
    "_unpushed_ahead_of_mr": "dash_rpc.trees",
    "_read_cleanup_skipped": "dash_rpc.trees",
    "_cleanup_skip_for": "dash_rpc.trees",
    "tree_merge": "dash_rpc.trees",
    "tree_ready": "dash_rpc.trees",
    "tree_signoff": "dash_rpc.trees",
    "_native_worktrees": "dash_rpc.trees",
    "_git_refs_stamp": "dash_rpc.trees",
    "_git_upstream_sha": "dash_rpc.trees",
    "trees": "dash_rpc.trees",
    "_sidebar_scan": "dash_rpc.trees",
    "_sidebar_tree": "dash_rpc.trees",
    "_apply_sidebar_scan": "dash_rpc.trees",
    "mark_external": "dash_rpc.trees",
    "resume_agent": "dash_rpc.trees",
    "add_resume": "dash_rpc.trees",
    "add_resume_login": "dash_rpc.trees",
    "basement_panes": "dash_rpc.trees",
    "pane_events": "dash_rpc.trees",
    "tree": "dash_rpc.trees",
    "_tree_info_shortstat": "dash_rpc.trees",
    "tree_info": "dash_rpc.trees",
    "tree_session": "dash_rpc.trees",
    "outside_agent": "dash_rpc.trees",
    "tree_rm": "dash_rpc.trees",
    "page_hooks": "dash_rpc.trees",
    "tree_goal": "dash_rpc.trees",
    "_verify_thumbs_with_hash": "dash_rpc.trees",
    "_verify_thumbs": "dash_rpc.trees",
    "_preview_error": "dash_rpc.trees",
    "tree_preview": "dash_rpc.trees",
    "repo_cfg": "dash_rpc.trees",
    "tree_cfg": "dash_rpc.trees",
    "main_of": "dash_rpc.trees",
    "hook": "dash_rpc.trees",
    "_launch_available": "dash_rpc.trees",
    "_launch_chain": "dash_rpc.trees",
    "_launch_with_login": "dash_rpc.trees",
    "_tree_new_launch": "dash_rpc.trees",
    "tree_new": "dash_rpc.trees",
    "_untracked_patch": "dash_rpc.trees",
    "_untracked_diff": "dash_rpc.trees",
    "tree_diff": "dash_rpc.trees",
    "_agent_term": "dash_rpc.trees",
    "_notes_build": "dash_rpc.trees",
    "review_feedback": "dash_rpc.trees",
    "feedback": "dash_rpc.trees",
    "tree_hold": "dash_rpc.trees",
    "listeners": "dash_rpc.trees",
    "under": "dash_rpc.trees",
    "ports": "dash_rpc.trees",
    "trees_payload": "dash_rpc.trees",
    # dash_rpc.snapshot
    "BOARD_SAMPLE_TTL": "dash_rpc.snapshot",
    "BOARD_WORKTREE_FIELDS": "dash_rpc.snapshot",
    "GH_WORK": "dash_rpc.snapshot",
    "BoardAllow": "dash_rpc.snapshot",
    "window_scope_projects": "dash_rpc.snapshot",
    "board": "dash_rpc.snapshot",
    "_remember_board_agents": "dash_rpc.snapshot",
    "_recent_board_agents": "dash_rpc.snapshot",
    "_board_rows": "dash_rpc.snapshot",
    "board_json": "dash_rpc.snapshot",
    "gl_item": "dash_rpc.snapshot",
    "gh_item": "dash_rpc.snapshot",
    "gh_work": "dash_rpc.snapshot",
    "forge_line": "dash_rpc.snapshot",
    "forge": "dash_rpc.snapshot",
    "_forge_in_window": "dash_rpc.snapshot",
    "_scan_of": "dash_rpc.snapshot",
    "_seed_display_mains": "dash_rpc.snapshot",
    "_display_stages": "dash_rpc.snapshot",
    "_listed_worktrees": "dash_rpc.snapshot",
    "live_agents": "dash_rpc.snapshot",
    "DisplayFrame": "dash_rpc.snapshot",
    "snapshot": "dash_rpc.snapshot",
    "_puck_mr": "dash_rpc.snapshot",
    "_printed_since_scan": "dash_rpc.snapshot",
    "_live_wait": "dash_rpc.snapshot",
    "_full_send_status": "dash_rpc.snapshot",
    "_dashboard_puck": "dash_rpc.snapshot",
    "_board_snapshot": "dash_rpc.snapshot",
    "scan_error": "dash_rpc.snapshot",
    "usage_now": "dash_rpc.snapshot",
    "host_metrics_now": "dash_rpc.snapshot",
    "scan_facts": "dash_rpc.snapshot",
    # dash_rpc.stream
    "_STREAM_DROP": "dash_rpc.stream",
    "_stream_snapshot": "dash_rpc.stream",
    "_frame": "dash_rpc.stream",
    "_poked": "dash_rpc.stream",
    "_WAKE_R": "dash_rpc.stream",
    "_POKE_FD": "dash_rpc.stream",
    "_RELAY_SOCK": "dash_rpc.stream",
    "_RELAY_EVENTS": "dash_rpc.stream",
    "_RELAY_LAST": "dash_rpc.stream",
    "_poke": "dash_rpc.stream",
    "poke_streams": "dash_rpc.stream",
    "_take_stdin": "dash_rpc.stream",
    "_give_stdin": "dash_rpc.stream",
    "_woken": "dash_rpc.stream",
    "_nap": "dash_rpc.stream",
    "_queue_relay_events": "dash_rpc.stream",
    "_relay_frame": "dash_rpc.stream",
    "_stream": "dash_rpc.stream",
    "_basement_digest": "dash_rpc.stream",
    "_encode_delta_frame": "dash_rpc.stream",
    "_frame_digest": "dash_rpc.stream",
    "_next_rev": "dash_rpc.stream",
    "_stream_state": "dash_rpc.stream",
    # Re-exported helpers from sibling modules
    "AGENT_ADVICE": "dashboard_rows",
    "WorkspaceHosts": "dashboard_rows",
    "_advice_me": "dashboard_rows",
    "_normalize_row": "dashboard_rows",
    "advice": "dashboard_rows",
    "auto_parked": "dashboard_rows",
    "held_row": "dashboard_rows",
    "hidden_tree": "dashboard_rows",
    "hold_reply": "dashboard_rows",
    "live_asking": "dashboard_rows",
    "live_rows": "dashboard_rows",
    "live_stage": "dashboard_rows",
    "live_state": "dashboard_rows",
    "parked_by_hand": "dashboard_rows",
    "progress": "dashboard_rows",
    "scanned_reply": "dashboard_rows",
    "state_of": "dashboard_rows",
    "update_agent": "dashboard_rows",
    "AUTO": "prompt_store",
    "AUTO_HEAD": "prompt_store",
    "COMMON": "prompt_store",
    "CTRL_RE": "prompt_store",
    "DEFER": "prompt_store",
    "FULL_SEND_AUTO": "prompt_store",
    "HOLD_RE": "prompt_store",
    "KINDS": "prompt_store",
    "PROMPTS": "prompt_store",
    "PUSH_RULE": "prompt_store",
    "_agents_file": "prompt_store",
    "_atomic_write": "prompt_store",
    "_attach_auto": "prompt_store",
    "_set_prompt_agent": "prompt_store",
    "_strip_ctrl": "prompt_store",
    "auto_prompt": "prompt_store",
    "autorun": "prompt_store",
    "block_of": "prompt_store",
    "filled_prompt": "prompt_store",
    "full_send_ci": "prompt_store",
    "launch_choice": "prompt_store",
    "launch_flags": "prompt_store",
    "move_launch": "prompt_store",
    "moves": "prompt_store",
    "own_prompt": "prompt_store",
    "pick_of": "prompt_store",
    "prompt_agent": "prompt_store",
    "prompt_agents": "prompt_store",
    "prompt_of": "prompt_store",
    "prompt_vals": "prompt_store",
    "workspace_chain": "prompt_store",
    "_CODEX_HEAD_CACHE": "agent_sessions",
    "_claude_latest_session": "agent_sessions",
    "_codex_day_dirs": "agent_sessions",
    "_codex_rollout_head": "agent_sessions",
    "_explicit_session_id": "agent_sessions",
    "_parse_ts_ms": "agent_sessions",
    "_valid_session_id": "agent_sessions",
    "add_sessions": "agent_sessions",
    "agent_sessions": "agent_sessions",
    "created": "agent_sessions",
    "harness_bin": "agent_sessions",
    "in_window": "window_scope",
    "project_in": "window_scope",
    "window_only": "window_scope",
    "window_projects": "window_scope",
    "PathOwners": "_gl.tmux_screen",
}

_MODULE_EXPORTS = frozenset({
    "ade", "ade_common", "audit", "bins", "blocking", "calendar", "conflict_radar",
    "dashboard_thumbs", "diag", "external", "fcntl", "fullsend", "greenlight",
    "harness", "hashlib", "hook_relay", "host_metrics", "last_agent", "lifestage",
    "math", "placement", "select", "signal", "sqlite3", "stat", "subprocess",
    "subscriptions", "tasks", "threading", "trust", "usage", "uuid", "ws_state",
})


def _dash() -> Path:
    from dash_rpc.source import dash_dir  # noqa: PLC0415

    return dash_dir()


def _fast_cli_turn(argv: list[str]) -> bool:
    from dash_rpc.turn import fast_cli_turn  # noqa: PLC0415

    return fast_cli_turn(argv)


def __getattr__(name: str) -> Any:
    if name == "DASH":
        return _dash()
    if name == "_write_json":
        return importlib.import_module("_gl.state_io").write_json_atomic
    if name == "state_io":
        return importlib.import_module("_gl.state_io")
    if mod_name := _EXPORTS.get(name):
        return getattr(importlib.import_module(mod_name), name)
    if name in _MODULE_EXPORTS:
        return importlib.import_module(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _model_opts(a: list[str]) -> dict[str, Any]:
    import harness  # noqa: PLC0415

    opt: dict[str, Any] = {k: a[a.index("--" + k) + 1] for k in ("model", "effort") if "--" + k in a[:-1]}
    if ("model" in opt and not re.fullmatch(r"[\w.:/-]{1,80}", opt["model"])) or (
        "effort" in opt and not re.fullmatch(r"[\w.-]{1,40}", opt["effort"])
    ):
        sys.exit("bad --model/--effort")
    try:
        fbs = harness.parse_fallback_flags(a, value_flags=("--model", "--effort"))
    except ValueError:
        sys.exit("bad --fallback")
    if fbs is not None:
        opt["fallbacks"] = fbs
    return opt


def _print_answer(line: str) -> None:
    """An RPC's one JSON line; a cancelled pipe is not an error."""
    try:
        print(line, flush=True)
    except BrokenPipeError:
        with contextlib.suppress(OSError):
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _cli_json(a: list[str], fn: Any, base: dict[str, Any] | None = None, cap: int = 200, err_extra: dict[str, Any] | None = None) -> None:
    base = base or {}
    try:
        out = fn()
        line = json.dumps({**base, **out} if isinstance(out, dict) else out)
    except Exception as e:
        from dash_rpc.admin import oops as _oops  # noqa: PLC0415

        _resolve("oops", _oops)(a, e)
        line = json.dumps({**base, **(err_extra or {}), "error": str(e)[:cap]})
    _print_answer(line)


def _cli_run(a: list[str]) -> None:
    from dash_rpc.run_ops import run as _run  # noqa: PLC0415

    rest = a[2:]
    kind = rest[rest.index("--kind") + 1] if "--kind" in rest[:-1] else ""
    if kind and not re.fullmatch(r"[a-z_]{1,32}", kind):
        sys.exit("bad --kind")
    path: str | None = None
    if "--path" in rest:
        i = rest.index("--path")
        if i + 1 >= len(rest) or not rest[i + 1]:
            sys.exit("bad --path")
        path = rest[i + 1]
    saved, unattended = "--saved" in rest, "--unattended" in rest
    prompt = "" if saved and sys.stdin.isatty() else sys.stdin.read().strip()[:8000]
    run_fn = _resolve("run", _run)
    _cli_json(
        a,
        lambda: run_fn(a[1], prompt, kind=kind, saved=saved, unattended=unattended, path=path) if prompt or saved else {"error": "empty prompt"},
        {"name": a[1]},
    )


def _cli_ask_answer(a: list[str]) -> None:
    import diag  # noqa: PLC0415
    from dash_rpc.admin import oops as _oops  # noqa: PLC0415
    from dash_rpc.pane_ask import answer as _answer, answer_batch as _answer_batch, ask_user as _ask_user  # noqa: PLC0415

    opt = _model_opts(a)
    try:
        if a[0] == "ask":
            sug, write = "--suggest" in a[2:], "--write" in a[2:]
            with diag.span("ask") as sp:
                if write:
                    import asks  # noqa: PLC0415

                    with contextlib.redirect_stdout(sys.stderr):
                        r = asks.write_for(a[1]) or {"name": a[1], "error": "nothing of yours is waiting there"}
                else:
                    r = _resolve("ask_user", _ask_user)(a[1], suggest=sug, **opt)
                    if r.get("error") and not sug:
                        import asks  # noqa: PLC0415

                        with contextlib.redirect_stdout(sys.stderr):
                            r = asks.write_for(a[1]) or r
                sp["op"] = "error" if r.get("error") else "suggest" if sug else r.get("kind")
            print(json.dumps(r))
            return
        import parking  # noqa: PLC0415

        batch, chat, pick = "--batch" in a[2:], "--chat" in a[2:], "--pick" in a[2:]
        back = None if chat else parking.asking(a[1])
        text = sys.stdin.read().strip()
        with diag.span("answer", op="batch" if batch else "chat" if chat else "answer") as sp:
            if not text:
                r = {"error": "empty answer"}
            elif len(text) > 200_000:  # never cut: the agent would act on half a reply
                r = {"error": "that reply is too long to send (over 200,000 characters): put it in a file and tell the agent where it is"}
            elif batch:
                try:
                    r = _resolve("answer_batch", _answer_batch)(a[1], (json.loads(text) or {}).get("answers"))
                except (ValueError, AttributeError):
                    r = {"error": "no answers to send"}
            else:
                r = _resolve("answer", _answer)(a[1], text, chat=chat, pick=pick)
            sp["result"] = "fail" if r.get("error") else r.get("via") or "pass"
            if not r.get("error"):
                parking.answered(back)
        print(json.dumps({"name": a[1], **r}))
    except Exception as e:
        _resolve("oops", _oops)(a, e)
        print(json.dumps({"name": a[1], "error": str(e)[:200]}))


CARD_KEY_RE = re.compile(r"^[\w .@+~(),/#=%:-]{1,240}\Z")


def _opt_path(rest: list[str]) -> tuple[str | None, list[str]]:
    """Extract an optional ``--path <value>`` from ``rest``, returning ``(path, remaining_args)``."""
    if "--path" not in rest:
        return None, rest
    i = rest.index("--path")
    if i + 1 >= len(rest) or not rest[i + 1] or "\x00" in rest[i + 1]:
        sys.exit("bad --path")
    return rest[i + 1], rest[:i] + rest[i + 2 :]


def _cli_log_op(a: list[str], rest: list[str], path: str | None) -> None:
    import log_view  # noqa: PLC0415
    from dash_rpc.transcripts import _ws_path, log_extras as _log_extras  # noqa: PLC0415

    req = int(rest[2]) if len(rest) == 3 else None
    base: dict[str, Any] = {
        "name": rest[0],
        **({"req": req} if req is not None else {}),
        **({"path": path} if path else {}),
    }
    kw = {"path": path} if path else {}
    if a[0] == "logextras":
        fn = lambda: _resolve("log_extras", _log_extras)(rest[0], **kw)
    else:
        fn = lambda: dict(zip(("text", "removed"), log_view.redact(sys.stdin.read(4 << 20), (rest[0], _resolve("_ws_path", _ws_path)(rest[0], **kw) or "")), strict=True))
    _cli_json(a, fn, base)


MERGE_EXPECTED_MAX = 4096


def _read_merge_expected() -> dict[str, Any] | None:
    """The MR a merge was confirmed for (stdin JSON from the app); no input: a caller that doesn't say."""
    if sys.stdin.isatty():
        return None
    raw = sys.stdin.read(MERGE_EXPECTED_MAX + 1)
    if len(raw) > MERGE_EXPECTED_MAX:
        raise ValueError("merge target payload too large")
    if not raw.strip():
        return None
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        obj = None
    if not isinstance(obj, dict):
        raise ValueError("invalid merge target payload")
    return obj


def _cli_tree(a: list[str]) -> None:
    from dash_rpc import run_ops, trees as tmod  # noqa: PLC0415

    op, arg = a[1], a[2]
    base: dict[str, Any] = {"op": op, "path": arg}

    def new() -> Any:
        o = json.loads(sys.stdin.read(8193) or "{}")
        base["name"] = str(o.get("name") or "")[:100]  # which one this answers: the page may have several on their way
        return _resolve("tree_new", tmod.tree_new)(arg, o)

    def info() -> Any:
        import contextvars  # noqa: PLC0415
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

        info_fn = _resolve("tree_info", tmod.tree_info)
        sess_fn = _resolve("tree_session", tmod.tree_session)
        with ThreadPoolExecutor(max_workers=1) as pool:
            f_sess = pool.submit(contextvars.copy_context().run, sess_fn, arg)
            return {**info_fn(arg), **f_sess.result()}

    dispatch: dict[str, Any] = {
        "info": info,
        "merge": lambda: _resolve("tree_merge", tmod.tree_merge)(arg, automatic=False, expected=_read_merge_expected()),
        "auto-merge": lambda: _resolve("tree_merge", tmod.tree_merge)(arg, automatic=True),
        "ready": lambda: _resolve("tree_ready", tmod.tree_ready)(arg),
        "signoff": lambda: _resolve("tree_signoff", tmod.tree_signoff)(arg),
        "rm": lambda: _resolve("tree_rm", tmod.tree_rm)(arg, "--force" in a[3:], sys.stdin.read()[:2000]),
        "goal": lambda: _resolve("tree_goal", tmod.tree_goal)(arg, sys.stdin.read()[:2000]),
        "diff": lambda: _resolve("tree_diff", tmod.tree_diff)(arg, sys.stdin.read(20).strip()),
        "new": new,
        "attempt": lambda: _resolve("tree_attempt", run_ops.tree_attempt)(arg, sys.stdin.read(2048)),
        "reset-attempts": lambda: _resolve("tree_reset_attempts", run_ops.tree_reset_attempts)(arg),
        "preview": lambda: _resolve("tree_preview", tmod.tree_preview)(arg, sys.stdin.read(4096)),
        "feedback": lambda: (
            _resolve("review_feedback", tmod.review_feedback)(arg, sys.stdin.read(tmod.FEEDBACK_MAX + 1), a[3])
            if len(a) == 4
            else _resolve("feedback", tmod.feedback)(arg, sys.stdin.read(tmod.FEEDBACK_MAX * 2))
        ),
        "hold": lambda: _resolve("tree_hold", tmod.tree_hold)(arg, sys.stdin.read(8).strip() == "on"),
        "tell": lambda: tmod.tree_tell(arg, sys.stdin.read(4097)),
        "back": lambda: tmod.tree_back(sys.stdin.read(20480)),
        "cfg": lambda: _resolve("tree_cfg", tmod.tree_cfg)(arg, sys.stdin.read(32769)),
    }
    _cli_json(a, dispatch[op], base, cap=300)


def _cli_named_ws(a: list[str]) -> bool:
    cmd = a[0]
    if cmd == "page":
        from dash_rpc.page_design import page as _page  # noqa: PLC0415

        at = {"path": a[a.index("--path") + 1]} if "--path" in a[:-1] else {}
        _cli_json(a, lambda: _resolve("page", _page)(a[1], "--fresh" in a, "--quick" in a, **at, **_model_opts(a)), {"name": a[1]})
    elif cmd == "suggest":
        from dash_rpc.page_design import suggest as _suggest  # noqa: PLC0415

        path, rest = _opt_path(a[1:])
        if not rest or rest[0] in ("--model", "--effort", "--fallback", "--no-fallback", "--path") or not NAME_RE.match(rest[0]):
            return False
        base: dict[str, Any] = {"name": rest[0], **({"path": path} if path else {})}
        kw = {"path": path} if path else {}
        _cli_json(a, lambda: _resolve("suggest", _suggest)(rest[0], **kw, **_model_opts(rest)), base)
    elif cmd == "run":
        _cli_run(a)
    elif cmd in ("ask", "answer"):
        _cli_ask_answer(a)
    elif cmd == "transcript":
        from dash_rpc.transcripts import transcript as _transcript  # noqa: PLC0415

        path, rest = _opt_path(a[1:])
        if not rest or rest[0] in ("--before", "--path") or not NAME_RE.match(rest[0]):
            return False
        before = rest[rest.index("--before") + 1] if "--before" in rest[:-1] else None
        if before and not re.fullmatch(r"[\w.-]{1,200}:\d{1,9}", before):
            sys.exit("bad --before")
        base = {"name": rest[0], **({"path": path} if path else {})}
        kw = {"path": path} if path else {}
        _cli_json(a, lambda: _resolve("transcript", _transcript)(rest[0], before, **kw), base)
    else:
        return False
    return True


def _cli_admin_ops(a: list[str]) -> bool:
    import ws_state  # noqa: PLC0415

    if a[:2] == ["fullsend", "config"]:
        import fullsend  # noqa: PLC0415

        try:
            fullsend.main(a[1:])
        except SystemExit:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "usage: dash.py fullsend config [--model M] [--effort E] [--min-confidence V]",
                        **fullsend.conf(),
                        **fullsend.confidence_info(),
                    }
                )
            )
        return True
    path, rest = _opt_path(a[1:])
    if len(rest) != 2 or not (CARD_KEY_RE.match(rest[1]) or ws_state.MR_REF_RE.match(rest[1])):
        return False
    base: dict[str, Any] = {"op": rest[0], "name": rest[1], **({"path": path} if path else {})}
    kw = {"path": path} if path else {}
    if a[0] == "steward" and rest[0] in ("on", "off", "confirm", "log"):
        from dash_rpc.admin import steward_op as _steward_op  # noqa: PLC0415

        _cli_json(a, lambda: _resolve("steward_op", _steward_op)(rest[0], rest[1], **kw), base, cap=300)
        return True
    if a[0] == "fullsend" and rest[0] in ("on", "off"):
        from dash_rpc.admin import fullsend_op as _fullsend_op  # noqa: PLC0415

        _cli_json(a, lambda: _resolve("fullsend_op", _fullsend_op)(rest[0], rest[1], **kw), base, cap=300, err_extra={"ok": False})
        return True
    return False


def _cli_park_or_log(a: list[str]) -> bool:
    path, rest = _opt_path(a[1:])
    if a[0] == "park":
        if len(rest) != 2 or not NAME_RE.match(rest[0]) or rest[1] not in ("on", "off"):
            return False
        from dash_rpc.run_ops import park as _park  # noqa: PLC0415

        base: dict[str, Any] = {"name": rest[0], **({"path": path} if path else {})}
        kw = {"path": path} if path else {}
        _cli_json(a, lambda: _resolve("park", _park)(rest[0], rest[1] == "on", **kw), base)
        return True
    if len(rest) in (1, 3) and NAME_RE.match(rest[0]) and (len(rest) == 1 or (rest[1] == "--req" and rest[2].isdigit())):
        _cli_log_op(a, rest, path)
        return True
    return False


def _cli_misc(a: list[str]) -> bool:
    if a[:1] in (["park"], ["logextras"], ["logshare"]):
        return _cli_park_or_log(a)
    if a[:1] == ["task"] and len(a) == 3 and NAME_RE.match(a[2]):
        from dash_rpc.admin import task as _task  # noqa: PLC0415

        _cli_json(a, lambda: _resolve("task", _task)(a[1], a[2], sys.stdin.read().strip()[: 20 << 20]), {"op": a[1], "arg": a[2]}, cap=300)
    elif a[:1] == ["turn"] and len(a) == 2 and SESSION_RE.match(a[1]):
        from dash_rpc.turn import turn as _turn  # noqa: PLC0415

        _cli_json(a, lambda: _resolve("turn", _turn)(a[1]), {"session": a[1]})
    elif a[:1] == ["usage-reset"] and len(a) == 3 and NAME_RE.match(a[1]):
        import subscriptions  # noqa: PLC0415
        from dash_rpc.admin import usage_reset as _usage_reset  # noqa: PLC0415

        if a[2] != "default" and not subscriptions.ID_RE.fullmatch(a[2]):
            return False
        _cli_json(
            a,
            lambda: _resolve("usage_reset", _usage_reset)(a[1], a[2], sys.stdin.read(4096)),
            {"provider": a[1], "subscription": a[2]},
            cap=300,
            err_extra={"ok": False, "status": "uncertain", "uncertain": True},
        )
    elif a[:1] == ["tree"] and len(a) >= 3 and a[1] in _TREE_OPS and valid_tree_path(a[2]):
        _cli_tree(a)
    elif a[:1] in (["steward"], ["fullsend"]):
        return _cli_admin_ops(a)
    else:
        return False
    return True


def _cli_board_or_forge(a: list[str]) -> bool:
    if a[:1] == ["board"] and a[1:] in (["--all", "--json"], ["--json", "--all"]):
        from dash_rpc.snapshot import board_json as _board_json  # noqa: PLC0415

        print(json.dumps(_resolve("board_json", _board_json)()))
        return True
    if a[:1] == ["board"] and a[1:] in ([], ["--all"], ["--quick"], ["--all", "--quick"], ["--quick", "--all"]):
        from dash_rpc.snapshot import board as _board  # noqa: PLC0415

        only = False if "--all" in a else None
        board_fn = _resolve("board", _board)
        try:
            body = board_fn(only=only, with_ids=True, quick=True) if "--quick" in a else board_fn(only=only)
        except (FileNotFoundError, json.JSONDecodeError):  # none yet, or a damaged one the next scan writes again
            sys.exit("no scan yet: run greenlight.py scan first")
        if "--quick" in a:
            body, source = body
            for label, ts in (("Last full scan", source.scanned), ("Local worktree sample", source.observed)):
                if ts is not None:
                    print(f"{label} · {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(ts))}")
        print(body)
        return True
    if a[:1] == ["forge"] and a[1:] == ["--all"]:
        from dash_rpc.snapshot import forge as _forge  # noqa: PLC0415

        print(_resolve("forge", _forge)(only=False))
        return True
    if a[:1] == ["forge"] and (len(a) == 1 or (len(a) == 2 and re.fullmatch(r"[\w.-]+(/[\w.-]+)+", a[1]))):
        from dash_rpc.snapshot import forge as _forge  # noqa: PLC0415

        print(_resolve("forge", _forge)(a[1] if len(a) == 2 else None))
        return True
    return False


def _cli_core(a: list[str]) -> bool:
    if a[:1] == ["snapshot"]:
        import usage  # noqa: PLC0415
        from dash_rpc.snapshot import snapshot as _snapshot  # noqa: PLC0415

        with usage.nonblocking(detached=True):
            print(json.dumps(_resolve("snapshot", _snapshot)(), separators=(",", ":")))
    elif a[:1] == ["stream"]:
        from dash_rpc.stream import _stream as _stream_fn  # noqa: PLC0415

        try:
            every = max(1.0, float(a[1])) if len(a) > 1 else 10.0
        except ValueError:
            every = 10.0
        _resolve("_stream", _stream_fn)(every, with_trees="--trees" in a)
    elif a[:1] == ["trees"]:
        import usage  # noqa: PLC0415
        from dash_rpc.trees import trees_payload as _trees_payload  # noqa: PLC0415

        with usage.nonblocking(detached=True):
            print(json.dumps(_resolve("trees_payload", _trees_payload)(), separators=(",", ":")))
    elif a[:1] == ["stats"] and a[1:] in ([], ["--since", "7d"], ["--since", "30d"]):
        from dash_rpc.admin import stats as _stats  # noqa: PLC0415

        window = a[2] if len(a) == 3 else "7d"
        _cli_json(a, lambda: _resolve("stats", _stats)(window), {"window": window})
    else:
        return False
    return True


def main(argv: list[str] | None = None) -> None:
    a = sys.argv[1:] if argv is None else argv
    if _cli_core(a) or _cli_board_or_forge(a):
        return
    if len(a) > 1 and NAME_RE.match(a[1]) and _cli_named_ws(a):
        return
    if not _cli_misc(a):
        sys.exit(__doc__)


__all__ = ["DashDataSource", "HIST_RE", "NAME_RE", "SESSION_RE", "TASK_ID_RE", "TREE_PATH_RE", "main", "valid_tree_path"]

if __name__ == "__main__":
    if _fast_cli_turn(sys.argv[1:]):
        sys.exit(0)
    import diag

    diag.install("dash")
    main()
