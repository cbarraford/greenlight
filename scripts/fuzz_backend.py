#!/usr/bin/env python3
"""fuzz_backend: Deterministic, isolated stateful backend protocol, TOCTOU, agent-state & CLI fuzzer.

Runs strictly inside temporary directories and private tmux sockets — never touches
the real `~/.greenlight`, production tmux servers, or the network.

CLI usage:
    python3 scripts/fuzz_backend.py [--seed N] [--suite NAME] [--json]
    python3 scripts/fuzz_backend.py --smoke      the fast suites on three seeds (PR CI, `make fuzz-smoke`)
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import random
import select
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import diag  # noqa: E402

VALID_ORACLES = frozenset({"python_exception", "security", "process_leak", "harness_error"})
ADVERSARIAL_STRINGS = (
    "",
    "   ",
    "Advice: do it",
    "Label\nBody line",
    '"\'nested\'"',
    "\u202e\U0001f680" + ("a" * 300),
    "1. One\n2. Two\n❯",
    '"><img src=x onerror="window.__pwned=1">',
    "line1\rline2\u2028line3\u2029line4",
    "semi; $(echo nope) `tick` | cat\x00nul",
)
CORRUPT_JSON_PAYLOADS = (
    "",
    "{truncated",
    "[]",
    "null",
    "123",
    '"just-a-string"',
    '{"ws": null, "activity": "not-a-list", "updated": "bad"}',
)


def make_finding(
    *,
    oracle: str,
    fixture: str,
    title: str,
    summary: str,
    details: str,
    where: str,
    reproducible: bool,
    repro_cmd: str,
) -> dict[str, Any]:
    """Build a normalized finding dict conforming to the bughunt backend_fuzz contract."""
    norm_oracle = oracle if oracle in VALID_ORACLES else "python_exception"
    return {
        "oracle": norm_oracle,
        "track": "backend_fuzz",
        "fixture": fixture,
        "title": title[:140],
        "summary": summary[:400],
        "details": details[:4000],
        "where": where[:160],
        "reproducible": bool(reproducible),
        "repro_cmd": repro_cmd,
    }


def _repro(seed: int, suite: str) -> str:
    return f"python3 scripts/fuzz_backend.py --seed {int(seed)} --suite {suite}"


def _tb_where(exc: BaseException, fallback: str) -> str:
    frames = traceback.extract_tb(exc.__traceback__)
    for fr in reversed(frames):
        p = Path(fr.filename)
        if p.parent == SCRIPTS_DIR and p.name != "fuzz_backend.py":
            return f"scripts/{p.name}:{fr.lineno}:{fr.name}"
    return fallback


_UNSET: Any = object()  # the module had no such global: its __getattr__ works the path out from GREENLIGHT_HOME each time


def _patch_module_paths(home: Path, tmux_socket: str) -> list[tuple[Any, str, Any]]:
    """Temporarily repoint already-imported module path globals to isolated tempdirs."""
    updates: list[tuple[str, str, Any]] = [
        ("greenlight", "STATE", home),
        ("ws_state", "STATE", home),
        ("ws_state", "DIR", home / "state"),
        ("ws_state", "MEMORY", home / "memory"),
        ("autonomy", "STATE", home),
        ("autonomy", "MEMORY", home / "MEMORY.md"),
        ("decisions", "STATE", home),
        ("decisions", "FILE", home / "decisions.jsonl"),
        ("blocking", "FILE", home / "blocks.json"),
        ("dash", "DASH", home / "dash"),
        ("dash", "MEMORY", home / "memory"),
        ("dwim", "STATE", home),
        ("dwim", "DWIM", home / "dwim"),
        ("lifestage", "STATE", home),
        ("lifestage", "CHECKS", home / "checks"),
        ("cleanup", "LOG", home / "log.jsonl"),
        ("adopt", "DISMISSED", home / "dismissed.json"),
        ("adopt", "STATE_FILE", home / "adopt.json"),
        ("adopt", "LOG", home / "log.jsonl"),
        ("ade_common", "GOALS", home / "goals.json"),
        ("ade_basement", "HOME", home),
        ("ade_basement", "REPOS", home / "repos.json"),
        ("ade_basement", "BRIEFS", home / "briefs"),
        ("ade_basement", "TMUX_SOCKET", tmux_socket),
        ("last_agent", "HOME", home),
        ("last_agent", "FILE", home / "last_agent.json"),
    ]
    saved: list[tuple[Any, str, Any]] = []
    for mod_name, attr, new_val in updates:
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, attr):
            saved.append((mod, attr, vars(mod).get(attr, _UNSET)))
            setattr(mod, attr, new_val)
    return saved


@contextlib.contextmanager
def isolated_env(seed: int) -> Iterator[tuple[Path, str]]:
    """Isolate GREENLIGHT_HOME and cached module globals inside a fresh tempdir."""
    tmux_sock = f"gl-fuzz-{os.getpid()}-{seed % 100000}"
    prev_env = {k: os.environ.get(k) for k in ("GREENLIGHT_HOME", "GREENLIGHT_TMUX_SOCKET", "GREENLIGHT_USAGE")}
    prev_leak = getattr(diag, "_leak", False)
    with tempfile.TemporaryDirectory(prefix="gl-fuzz-home-") as td:
        home = Path(td).resolve()
        os.environ["GREENLIGHT_HOME"] = str(home)
        os.environ["GREENLIGHT_TMUX_SOCKET"] = tmux_sock
        os.environ["GREENLIGHT_USAGE"] = "off"
        diag._leak = False
        saved = _patch_module_paths(home, tmux_sock)
        try:
            yield home, tmux_sock
        finally:
            for mod, attr, old_val in reversed(saved):
                if old_val is _UNSET:  # setting it would pin the module to this home for good
                    delattr(mod, attr)
                else:
                    setattr(mod, attr, old_val)
            diag._leak = prev_leak
            for k, old_v in prev_env.items():
                if old_v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = old_v


def _run_probe_cases(
    cases: list[tuple[str, Callable[..., Any], tuple[Any, ...]]],
    fixture: str,
    seed: int,
    suite: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, fn, call_args in cases:
        try:
            fn(*call_args)
        except Exception as exc:
            where = _tb_where(exc, f"scripts/{label}")
            key = f"{where}:{type(exc).__name__}"
            if key in seen:
                continue
            seen.add(key)
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture=fixture,
                    title=f"Backend crash in `{label}`: {type(exc).__name__}",
                    summary=f"{label} raised {type(exc).__name__}: {str(exc)[:200]}",
                    details=f"where={where}\nargs={call_args!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, suite),
                )
            )
    return findings


# ---------------------------------------------------------------------------
# Suite 1: Core parser & validator property fuzz
# ---------------------------------------------------------------------------

def _parser_pure_cases(rng: random.Random) -> list[tuple[str, Callable[..., Any], tuple[Any, ...]]]:
    import dash
    import dwim
    import lifestage

    layouts: list[dict[str, Any]] = [
        {},
        {"puck": None, "tiles": None, "wide": None},
        {"puck": {"widget": "meter", "props": {}}, "tiles": [{"widget": "note", "title": None, "props": {}}], "wide": {"widget": "files", "props": {}}},
        {"puck": {"widget": "bad", "props": []}, "tiles": ["not-a-dict", {"widget": "stat", "props": "bad"}], "wide": 123},
        {"puck": {"widget": "note", "props": {"text": "x" * 2000}}, "tiles": [None] * 8, "wide": []},
    ]
    pucks: list[dict[str, Any]] = [
        {"name": "fix-auth", "project": "acme/w", "repo": "w", "goal": "Fix auth", "state": "needs", "step": "review", "owner": "me", "branch": "fix-auth", "agent": {"state": "waiting"}},
        {"name": "empty-fields", "project": "", "repo": "", "goal": "", "state": "quiet", "step": "freeform", "owner": "parked", "branch": "", "agent": {}},
    ]
    bad_rows: list[dict[str, Any]] = [
        {},
        {"project": None, "agent": None, "next": None},
        {"project": 123, "agent": "broken", "next": ["bad"]},
        {"project": "acme/w", "agent": {"state": None, "last": 42}, "next": {"action": {"x": 1}}},
    ]
    cases: list[tuple[str, Callable[..., Any], tuple[Any, ...]]] = [
        ("dash.py:validate", dash.validate, (lay,)) for lay in layouts
    ]
    cases.extend(("dash.py:_normalize_row", dash._normalize_row, (dict(row),)) for row in bad_rows)
    for text in ADVERSARIAL_STRINGS:
        cases.append(("dash.py:split_label", dash.split_label, (text,)))
        cases.append(("dash.py:split_advice", dash.split_advice, (text,)))
        cases.append(("lifestage.py:sentence", lifestage.sentence, (text,)))
        cases.append(("dwim.py:grammar", dwim.grammar, (text, pucks, "fix-auth")))
        cases.append(("dwim.py:plan", dwim.plan, ({"text": text, "pucks": pucks},)))
    tails: tuple[list[str], ...] = (
        [],
        ["❯ 1. A", "  2. B"],
        ["☐ Plan", "│ Q?", "❯ 1. X", "   desc", "────"],
        list(ADVERSARIAL_STRINGS[:5]),
    )
    for tail in tails:
        cases.append(("dash.py:menu", dash.menu, (tail,)))
        cases.append(("dash.py:picker", dash.picker, (tail,)))
    verbs = ("park", "unpark", "merge", "delete", "open", "retry", "status", "focus", "")
    for _ in range(16):
        cmd = f"{rng.choice(verbs)} {rng.choice(ADVERSARIAL_STRINGS[:6])}"
        cases.append(("dwim.py:grammar", dwim.grammar, (cmd, pucks, rng.choice(("fix-auth", "", None)))))
    return cases


def _fuzz_ws_state_and_trees(home: Path, seed: int) -> list[dict[str, Any]]:
    import ws_state

    findings: list[dict[str, Any]] = []
    state_dir = home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    seen: set[str] = set()
    for idx, raw in enumerate(CORRUPT_JSON_PAYLOADS):
        name = f"corrupt-{idx}"
        (state_dir / f"{ws_state.safe(name)}.json").write_text(raw, encoding="utf-8")
        try:
            loaded = ws_state.load(name)
            if not isinstance(loaded, dict):
                raise TypeError(f"ws_state.load returned {type(loaded).__name__}")
        except Exception as exc:
            where = _tb_where(exc, "scripts/ws_state.py:load")
            key = f"{where}:{type(exc).__name__}"
            if key not in seen:
                seen.add(key)
                findings.append(
                    make_finding(
                        oracle="python_exception",
                        fixture="parsers",
                        title=f"ws_state.load crashes on corrupt state JSON ({type(exc).__name__})",
                        summary=f"ws_state.load({name!r}) raised {type(exc).__name__} on payload {raw!r}: {exc}",
                        details=f"where={where}\npayload={raw!r}",
                        where=where,
                        reproducible=True,
                        repro_cmd=_repro(seed, "parsers"),
                    )
                )
    findings.extend(_fuzz_ws_keyed_and_dash_trees(home, seed))
    return findings


def _fuzz_ws_keyed_and_dash_trees(home: Path, seed: int) -> list[dict[str, Any]]:
    import dash
    import ws_state

    findings: list[dict[str, Any]] = []
    weird_rows: list[list[dict[str, Any]]] = [
        [],
        [{"id": "1", "name": "dup", "path": "/a/dup"}, {"id": "2", "name": "dup", "path": "/b/dup"}],
        [{"id": "3", "name": "", "path": ""}, {"id": "4", "name": "../escape", "path": str(home / "x")}],
    ]
    for rows in weird_rows:
        try:
            ws_state.keyed([dict(r) for r in rows], migrate=False)
        except Exception as exc:
            where = _tb_where(exc, "scripts/ws_state.py:keyed")
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="parsers",
                    title=f"ws_state.keyed crashed: {type(exc).__name__}",
                    summary=f"ws_state.keyed raised {type(exc).__name__}: {exc}",
                    details=f"where={where}\nrows={rows!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, "parsers"),
                )
            )
    for raw in CORRUPT_JSON_PAYLOADS:
        (home / "last.json").write_text(raw, encoding="utf-8")
        try:
            dash.trees(listings={"native": []})
        except Exception as exc:
            where = _tb_where(exc, "scripts/dash.py:trees")
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="parsers",
                    title=f"dash.trees crashed on corrupt last.json ({type(exc).__name__})",
                    summary=f"dash.trees() raised {type(exc).__name__} for last.json={raw!r}: {exc}",
                    details=f"where={where}\npayload={raw!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, "parsers"),
                )
            )
            break
    return findings


def _check_dwim_destructive_invariant(seed: int) -> list[dict[str, Any]]:
    import dwim

    pucks = [
        {"name": "auth-fix", "path": "/w/auth-fix", "repo": "widgets", "state": "needs",
         "mr": {"ref": "!42", "title": "Auth fix", "pipeline": "failed"}, "agent": {"state": "idle"}},
    ]
    for cmd in ("merge !42", "delete auth-fix", "rm auth-fix", "merge all"):
        res = dwim.plan({"text": cmd, "pucks": pucks})
        if isinstance(res, dict) and res.get("actions"):
            return [
                make_finding(
                    oracle="security",
                    fixture="parsers",
                    title=f"DWIM planned direct destructive action for {cmd!r}",
                    summary=f"dwim.plan returned non-empty actions for destructive utterance {cmd!r}",
                    details=f"result={res!r}",
                    where="scripts/dwim.py:plan",
                    reproducible=True,
                    repro_cmd=_repro(seed, "parsers"),
                )
            ]
    return []


def fuzz_parsers(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 1: Core parser, validator, ws_state and dash.trees property fuzzing."""
    rng = random.Random(seed + 101)
    with isolated_env(seed) as (home, _):
        findings = _run_probe_cases(_parser_pure_cases(rng), "parsers", seed, "parsers")
        findings.extend(_fuzz_ws_state_and_trees(home, seed))
        findings.extend(_check_dwim_destructive_invariant(seed))
        return findings


# ---------------------------------------------------------------------------
# Suite 2: Agent state, external, autonomy & pane_log fuzz
# ---------------------------------------------------------------------------

def _fuzz_ade_common(rng: random.Random, seed: int) -> list[dict[str, Any]]:
    import ade_common

    findings: list[dict[str, Any]] = []
    escapes = ("\x1b[0m", "\x1b[1m", "\x1b[2m", "\x1b[32m", "\x1b[38;5;208m", "\x1b]0;✳ Claude\x07", "\r")
    corpus: list[list[str]] = [
        [],
        ["Do you trust the files in this folder?", "❯ 1. Yes, proceed", "  2. No, exit"],
        ["Allow Bash(rm -rf /tmp/x)?", "❯ 1. Yes", "  2. Always allow", "  3. No"],
        ["\x1b[1m❯\x1b[0m \x1b[2mTry 'fix the tests'\x1b[0m"],
        ["⠋ Thinking…", "Running pytest -q"],
        ["You've hit your usage limit", "Press enter to continue"],
    ]
    for _ in range(25):
        lines = [
            "".join(rng.choices(escapes + ADVERSARIAL_STRINGS[:5], k=rng.randint(1, 5)))
            for _ in range(rng.randint(0, 8))
        ]
        corpus.append(lines)
    for lines in corpus:
        try:
            cleaned = [ade_common.plain(ln) for ln in lines]
            if any("\x1b[" in c or "\x1b]" in c for c in cleaned):
                findings.append(
                    make_finding(
                        oracle="python_exception",
                        fixture="agent_state",
                        title="ade_common.plain leaked raw ANSI escape sequence",
                        summary="ANSI CSI/OSC escape sequence survived ade_common.plain()",
                        details=f"lines={lines!r}\ncleaned={cleaned!r}",
                        where="scripts/ade_common.py:plain",
                        reproducible=True,
                        repro_cmd=_repro(seed, "agent_state"),
                    )
                )
                break
            ade_common.draft(cleaned)
            ade_common.prompt_ask(cleaned)
            ade_common.screen_state(cleaned)
        except Exception as exc:
            where = _tb_where(exc, "scripts/ade_common.py:screen_state")
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="agent_state",
                    title=f"ade_common classifier crashed: {type(exc).__name__}",
                    summary=f"ade_common raised {type(exc).__name__}: {exc}",
                    details=f"where={where}\nlines={lines!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, "agent_state"),
                )
            )
            break
    # Invariant: trust/approval prompts must never report done/finished
    approval_screen = ["Do you trust the files in this folder?", "❯ 1. Yes, proceed", "  2. No, exit"]
    st = ade_common.screen_state(approval_screen)
    if st.get("state") in ("done", "finished"):
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="agent_state",
                title="Approval/trust prompt misclassified as done",
                summary=f"ade_common.screen_state returned {st!r} for trust prompt",
                details=f"screen={approval_screen!r}",
                where="scripts/ade_common.py:screen_state",
                reproducible=True,
                repro_cmd=_repro(seed, "agent_state"),
            )
        )
    return findings


def _fuzz_external_and_autonomy(home: Path, seed: int) -> list[dict[str, Any]]:
    import autonomy
    import external

    cases: list[tuple[str, Callable[..., Any], tuple[Any, ...]]] = [
        ("external.py:agent_of", external.agent_of, (argv,))
        for argv in ("", "claude --resume", "/usr/local/bin/codex exec", "agy chat", "node /x/opencode", "   \x00bad")
    ]
    cases.extend(
        ("external.py:etime_secs", external.etime_secs, (et,))
        for et in ("", "00:05", "12:34", "02:03:04", "1-02:03:04", "-1:00", "abc", "99-99:99:99")
    )
    cases.extend(
        ("external.py:quiet", external.quiet, (ag, 60))
        for ag in ({}, {"out_at": None}, {"out_at": 0}, {"out_at": time.time() + 999})
    )
    cases.append(
        ("external.py:by_worktree", external.by_worktree, ([str(home / "wt-a"), str(home / "wt-b")], []))
    )
    for opt in ADVERSARIAL_STRINGS[:6]:
        cases.append(("autonomy.py:risk", autonomy.risk, (opt,)))
        cases.append(("autonomy.py:norm", autonomy.norm, (opt,)))
        cases.append(("autonomy.py:match", autonomy.match, (opt, ["Yes", "No", "Hold off"])))
    cases.extend(
        ("autonomy.py:tier_of", autonomy.tier_of, (p, "low", True))
        for p in (-0.1, 0.0, 0.5, 0.99, 1.5)
    )
    findings = _run_probe_cases(cases, "agent_state", seed, "agent_state")

    # Test autonomy.propose / gate with default settings + offline decide stub verifying str-only args
    class _StubDecide:
        @staticmethod
        def choice(context: Any, question: Any, options: Any) -> dict[str, Any]:
            json.dumps({"context": context, "question": question, "options": options})
            return {"index": 0, "confidence": 0.8, "probs": {options[0]: 0.8}, "provider": "stub"}

        @staticmethod
        def score(text: Any, rubric: Any) -> dict[str, Any]:
            json.dumps({"text": text, "rubric": rubric})
            return {"score": 0.7, "provider": "stub"}

    orig_decide = autonomy.decide
    autonomy.decide = _StubDecide  # type: ignore[assignment]
    try:
        autonomy.norm(Path(home / "sample-ws"))
        autonomy.propose("delete-workspace", "Remove merged workspace?\nOptions: Delete | Keep", recs=[], s=None)
        autonomy.gate("check-in", "Workspace idle for 2h", recs=[], s=None)
        autonomy.gate("watch", "", recs=[], s=None)
    except Exception as exc:
        where = _tb_where(exc, "scripts/autonomy.py:propose")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="agent_state",
                title=f"autonomy failed on Path/str contract: {type(exc).__name__}",
                summary=f"autonomy raised {type(exc).__name__}: {exc}",
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "agent_state"),
            )
        )
    finally:
        autonomy.decide = orig_decide
    return findings


def _fuzz_pane_log(home: Path, rng: random.Random, seed: int) -> list[dict[str, Any]]:
    import pane_log

    findings: list[dict[str, Any]] = []
    chunks = [
        (1000, "\x1b[32m⠋ Working\r\x1b[2K⠙ Working\r\nDone line\n"),
        (1001, "\x1b[38;5;"),
        (1002, "208mcontinued\x1b[0m\n" + ("x" * 2048) + "\n"),
        (1003, "\r\n\r\n   \n\x00ctrl\x07bell\n"),
    ]
    try:
        entries = pane_log.parse_chunks(chunks, "mc-fuzz1", gen=0, final=True)
        pane_log.detect_tool(entries)
    except Exception as exc:
        where = _tb_where(exc, "scripts/pane_log.py:parse_chunks")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="agent_state",
                title=f"pane_log.parse_chunks crashed: {type(exc).__name__}",
                summary=str(exc)[:200],
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "agent_state"),
            )
        )

    log_dir = home / "nested" / "pane-logs"
    # 1. Corrupt / truncated JSONL read resilience
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "mc-corrupt.jsonl").write_text("{bad json\n[]\nnull\n{\"t\":\"x\"}\n", encoding="utf-8")
    try:
        res = pane_log.read_session("mc-corrupt", limit=50, log_dir=log_dir)
        if not isinstance(res, dict):
            raise TypeError(f"unexpected return type {type(res).__name__}")
    except Exception as exc:
        where = _tb_where(exc, "scripts/pane_log.py:read_session")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="agent_state",
                title=f"pane_log.read_session crashed on corrupt JSONL: {type(exc).__name__}",
                summary=str(exc)[:200],
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "agent_state"),
            )
        )

    # 2. Missing parent dir + rotation + concurrent writer lock contention
    missing_dir = home / "fresh-sub" / "logs"
    r_fd, w_fd = os.pipe()
    payload = (b"\x1b[32m\xe2\xa0\x8b Spin\r" * 40) + b"hello \xff\xfe bad utf8\n" + (b"line " + b"A" * 300 + b"\n") * 25
    errs: list[Exception] = []

    def _writer() -> None:
        try:
            os.write(w_fd, payload)
        finally:
            os.close(w_fd)

    wt = threading.Thread(target=_writer, daemon=True)
    wt.start()
    try:
        pane_log.record(session="mc-rot1", cwd=str(home), max_bytes=4096, log_dir=missing_dir, in_fd=r_fd, agent="claude")
        pane_log.read_session("mc-rot1", limit=100, log_dir=missing_dir)
    except Exception as exc:
        errs.append(exc)
    finally:
        wt.join(timeout=3.0)
        with contextlib.suppress(OSError):
            os.close(r_fd)
    if errs:
        rec_err = errs[0]
        where = _tb_where(rec_err, "scripts/pane_log.py:record")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="agent_state",
                title=f"pane_log.record crashed during rotation/burst: {type(rec_err).__name__}",
                summary=str(rec_err)[:200],
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "agent_state"),
            )
        )
    _ = rng
    return findings


def fuzz_agent_state(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 2: Agent state, external, autonomy and pane_log fuzzing."""
    rng = random.Random(seed + 202)
    with isolated_env(seed) as (home, _):
        findings = _fuzz_ade_common(rng, seed)
        findings.extend(_fuzz_external_and_autonomy(home, seed))
        findings.extend(_fuzz_pane_log(home, rng, seed))
        return findings


# ---------------------------------------------------------------------------
# Suite 3: term_bridge & tmux TOCTOU / backpressure / leak fuzz
# ---------------------------------------------------------------------------

def _kill_tmux_server(sock: str) -> None:
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True, timeout=5)


def _list_tmux_sessions(sock: str) -> list[str]:
    try:
        cp = subprocess.run(
            ["tmux", "-L", sock, "list-sessions", "-F", "#{session_name}"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if cp.returncode != 0:
        return []
    return [ln.strip() for ln in cp.stdout.splitlines() if ln.strip()]


def _init_temp_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo_dir)], check=True, capture_output=True, timeout=10)
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "user.name=fuzz", "-c", "user.email=fuzz@localhost",
         "commit", "-q", "--allow-empty", "-m", "init"],
        check=True, capture_output=True, timeout=10,
    )


def _run_tmux_toctou_pass(ade_basement: Any, repo_dir: Path, sock: str) -> tuple[Exception, str] | None:
    stop_ev = threading.Event()

    def _churn_panes() -> None:
        idx = 0
        while not stop_ev.is_set() and idx < 24:
            sname = f"mc-churn-{idx}"
            idx += 1
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["tmux", "-f", "/dev/null", "-L", sock, "new-session", "-d", "-s", sname, "-c", str(repo_dir),
                     "sh", "-c", "printf '\\033]2;✳ Claude\\007hi\\n'; sleep 0.04"],
                    capture_output=True, timeout=5,
                )
            time.sleep(0.02)
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["tmux", "-L", sock, "kill-session", "-t", sname], capture_output=True, timeout=5)

    churn_t = threading.Thread(target=_churn_panes, daemon=True)
    churn_t.start()
    try:
        for _ in range(18):
            try:
                ade_basement.panes()
                ade_basement.worktrees()
                ade_basement.terminals()
                ade_basement.pane_states()
            except Exception as exc:
                return exc, _tb_where(exc, "scripts/ade_basement.py:worktrees")
            time.sleep(0.02)
    finally:
        stop_ev.set()
        churn_t.join(timeout=4.0)
    return None


def _fuzz_tmux_toctou(home: Path, sock: str, seed: int) -> list[dict[str, Any]]:
    import ade_basement

    findings: list[dict[str, Any]] = []
    repo_dir = home / "repo-toctou"
    _init_temp_git_repo(repo_dir)
    (home / "repos.json").write_text(json.dumps([str(repo_dir)]), encoding="utf-8")

    # Patch ade_basement module globals directly (in case imported here for first time)
    orig = (ade_basement.HOME, ade_basement.REPOS, ade_basement.BRIEFS, ade_basement.TMUX_SOCKET)
    ade_basement.HOME = home
    ade_basement.REPOS = home / "repos.json"
    ade_basement.BRIEFS = home / "briefs"
    ade_basement.TMUX_SOCKET = sock

    try:
        hit1 = _run_tmux_toctou_pass(ade_basement, repo_dir, sock)
        if hit1 is not None:
            exc, where = hit1
            hit2 = _run_tmux_toctou_pass(ade_basement, repo_dir, sock)
            confirmed = hit2 is not None
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="tmux_bridge",
                    title=f"ade_basement TOCTOU crash under tmux pane churn: {type(exc).__name__}",
                    summary=f"Concurrent pane exit caused {type(exc).__name__}: {str(exc)[:200]}",
                    details=f"where={where}\nconfirmed_passes={'2/2' if confirmed else '1/2'}",
                    where=where,
                    reproducible=confirmed,
                    repro_cmd=_repro(seed, "tmux_bridge"),
                )
            )
    finally:
        ade_basement.HOME, ade_basement.REPOS, ade_basement.BRIEFS, ade_basement.TMUX_SOCKET = orig
    return findings


def _read_bridge_lines(proc: subprocess.Popen[bytes], timeout_s: float) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if proc.stdout is None:
        return out
    fd = proc.stdout.fileno()
    deadline = time.monotonic() + timeout_s
    buf = b""
    while time.monotonic() < deadline:
        rem = max(0.05, deadline - time.monotonic())
        ready, _, _ = select.select([fd], [], [], rem)
        if not ready:
            break
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        buf += chunk
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            if line.strip():
                out.append(json.loads(line.decode("utf-8", errors="replace")))
        if any(ev.get("e") == "pong" for ev in out):
            break
    return out


def _fuzz_term_bridge_protocol(home: Path, sock: str, seed: int) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    env = {**os.environ, "GREENLIGHT_HOME": str(home), "GREENLIGHT_TMUX_SOCKET": sock}
    env.pop("TMUX", None)
    proc = subprocess.Popen(
        [sys.executable, str(SCRIPTS_DIR / "term_bridge.py"), "--socket", sock],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
    )
    try:
        big_paste = "\x1b[200~" + ("echo fuzz_payload_line\n" * 60) + "\x1b[201~"
        bad_utf8 = base64.b64encode(b"\xff\xfe\x1b[31m" + big_paste.encode()).decode("ascii")
        cmds: list[str] = [
            json.dumps({"op": "config", "tmux_opts": [], "hooks": []}),
            json.dumps({"op": "warm", "cwd": str(home)}),
            json.dumps({"op": "open", "id": "0:1", "session": "mc-fuzzbr", "cwd": str(home), "cols": 80, "rows": 24, "run": ""}),
            json.dumps({"op": "open", "id": "../bad", "session": "-bad-sess", "cwd": "/nonexistent/../../etc", "cols": -5, "rows": 0}),
            json.dumps({"op": "size", "id": "0:1", "cols": 99999, "rows": 1}),
            json.dumps({"op": "in", "id": "0:1", "d": bad_utf8}),
            "{malformed json line",
            json.dumps({"op": "unknown_op", "id": "0:1"}),
            json.dumps({"op": "close", "id": "0:1", "session": "mc-fuzzbr", "kill": True}),
            json.dumps({"op": "ping"}),
        ]
        assert proc.stdin is not None
        for line in cmds:
            proc.stdin.write((line + "\n").encode("utf-8"))
        proc.stdin.flush()
        events = _read_bridge_lines(proc, timeout_s=4.0)
        proc.stdin.close()
        rc = proc.wait(timeout=5.0)
        stderr_txt = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        if not any(ev.get("e") == "pong" for ev in events):
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="tmux_bridge",
                    title="term_bridge failed to answer ping after protocol fuzz",
                    summary=f"term_bridge exited rc={rc} without sending pong (events={len(events)})",
                    details=stderr_txt[-1500:],
                    where="scripts/term_bridge.py:TermBridge",
                    reproducible=True,
                    repro_cmd=_repro(seed, "tmux_bridge"),
                )
            )
        elif rc != 0:
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="tmux_bridge",
                    title=f"term_bridge exited non-zero ({rc}) on clean EOF",
                    summary=f"term_bridge returned exit code {rc} after protocol fuzz",
                    details=stderr_txt[-1500:],
                    where="scripts/term_bridge.py:main",
                    reproducible=True,
                    repro_cmd=_repro(seed, "tmux_bridge"),
                )
            )
    except Exception as exc:
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="tmux_bridge",
                title=f"term_bridge protocol fuzz error: {type(exc).__name__}",
                summary=str(exc)[:200],
                details=traceback.format_exc()[-1500:],
                where="scripts/term_bridge.py:main",
                reproducible=True,
                repro_cmd=_repro(seed, "tmux_bridge"),
            )
        )
    finally:
        with contextlib.suppress(OSError):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)
    leaked_warm = [s for s in _list_tmux_sessions(sock) if s.startswith("gl-warm-")]
    if leaked_warm:
        findings.append(
            make_finding(
                oracle="process_leak",
                fixture="tmux_bridge",
                title=f"term_bridge leaked standby tmux session(s): {leaked_warm[:3]}",
                summary=f"gl-warm-* standby session(s) survived clean bridge exit: {leaked_warm}",
                details=f"sessions={leaked_warm!r}",
                where="scripts/term_bridge.py:StandbyPool",
                reproducible=True,
                repro_cmd=_repro(seed, "tmux_bridge"),
            )
        )
    return findings


def fuzz_tmux_bridge(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 3: Isolated tmux TOCTOU churn and term_bridge protocol/backpressure/leak fuzz."""
    if not shutil.which("tmux"):
        return []
    with isolated_env(seed) as (home, sock):
        try:
            findings = _fuzz_tmux_toctou(home, sock, seed)
            findings.extend(_fuzz_term_bridge_protocol(home, sock, seed))
            return findings
        finally:
            _kill_tmux_server(sock)


# ---------------------------------------------------------------------------
# Suite 4: Bare-PATH, precheck exit-code & security boundary fuzz
# ---------------------------------------------------------------------------

def _fuzz_bare_path(home: Path, seed: int) -> list[dict[str, Any]]:
    import bins

    findings: list[dict[str, Any]] = []
    prev_path = os.environ.get("PATH")
    os.environ["PATH"] = "/usr/bin:/bin"
    try:
        (home / "config.json").write_text('{"bins": {"wt": "../evil", "tmux": "ok\\nx"}}', encoding="utf-8")
        for bad_ov in ("../evil", "a/b", "sh\nx", "sh\x00x"):
            res = bins.find("nonexistent-gl-tool-xyz", override=bad_ov)
            if res is not None:
                findings.append(
                    make_finding(
                        oracle="security",
                        fixture="cli_security",
                        title=f"bins.find accepted unsafe override {bad_ov!r}",
                        summary=f"bins.find returned {res!r} for unsafe override {bad_ov!r}",
                        details=f"override={bad_ov!r} -> {res!r}",
                        where="scripts/bins.py:_clean_override",
                        reproducible=True,
                        repro_cmd=_repro(seed, "cli_security"),
                    )
                )
                break
        bins.find("sh")
        bins.find("definitely-missing-tool-99999")
    except Exception as exc:
        where = _tb_where(exc, "scripts/bins.py:find")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="cli_security",
                title=f"bins.find crashed under bare PATH: {type(exc).__name__}",
                summary=str(exc)[:200],
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "cli_security"),
            )
        )
    finally:
        if prev_path is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = prev_path
    return findings


def _fuzz_precheck_contracts(home: Path, seed: int) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    checks = (
        ("greenlight", "scripts/greenlight.py:scan_cli",
         "import greenlight; greenlight.scan = lambda **kw: (_ for _ in ()).throw(RuntimeError('401 unauthorized')); "
         "greenlight.scan_cli('precheck')"),
        ("cleanup", "scripts/cleanup.py:main",
         "import sys, cleanup; sys.argv = ['cleanup.py', 'precheck']; "
         "cleanup.scan = lambda: (_ for _ in ()).throw(RuntimeError('connection refused')); cleanup.main()"),
    )
    env = {**os.environ, "GREENLIGHT_HOME": str(home), "PYTHONPATH": str(SCRIPTS_DIR)}
    for name, where, snippet in checks:
        cp = subprocess.run(
            [sys.executable, "-c", snippet],
            env=env, capture_output=True, text=True, timeout=15,
        )
        if cp.returncode != 2:
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="cli_security",
                    title=f"{name}.py precheck misclassified scan error as exit {cp.returncode} (expected 2)",
                    summary=f"{name}.py precheck exited {cp.returncode} on mocked auth/network crash; auto.py treats 1 as skipped",
                    details=f"stdout={cp.stdout[-400:]!r}\nstderr={cp.stderr[-400:]!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, "cli_security"),
                )
            )
    return findings


def _fuzz_branch_and_tar_security(home: Path, seed: int) -> list[dict[str, Any]]:
    import adopt
    import update

    findings: list[dict[str, Any]] = []
    for bad_branch in ("-f", "--upload-pack=evil", "../escape", "feat..bar", "a b", "bad\x00name", "a@{0}"):
        if adopt._valid_branch(bad_branch):
            findings.append(
                make_finding(
                    oracle="security",
                    fixture="cli_security",
                    title=f"adopt._valid_branch accepted unsafe branch {bad_branch!r}",
                    summary=f"Branch validation failed to reject {bad_branch!r}",
                    details=f"branch={bad_branch!r}",
                    where="scripts/adopt.py:_valid_branch",
                    reproducible=True,
                    repro_cmd=_repro(seed, "cli_security"),
                )
            )
            break

    evil_members = (
        ("../escape.txt", tarfile.REGTYPE, ""),
        ("/etc/passwd", tarfile.REGTYPE, ""),
        ("link", tarfile.SYMTYPE, "/etc/passwd"),
        ("hard", tarfile.LNKTYPE, "/etc/passwd"),
    )
    for mname, mtype, linkname in evil_members:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo(name=mname)
            ti.type = mtype
            if linkname:
                ti.linkname = linkname
            tf.addfile(ti, io.BytesIO(b"x") if mtype == tarfile.REGTYPE else None)
        buf.seek(0)
        with tarfile.open(fileobj=buf, mode="r") as tf:
            try:
                update._members_ok(tf, home / "unpack")
                findings.append(
                    make_finding(
                        oracle="security",
                        fixture="cli_security",
                        title=f"update._members_ok allowed unsafe tar member {mname!r}",
                        summary=f"Tar extraction guard failed to reject {mname!r} (type={mtype!r})",
                        details=f"member={mname!r} linkname={linkname!r}",
                        where="scripts/update.py:_members_ok",
                        reproducible=True,
                        repro_cmd=_repro(seed, "cli_security"),
                    )
                )
                break
            except update.UpdateError:
                pass
    return findings


def _fuzz_secret_and_session_security(seed: int) -> list[dict[str, Any]]:
    import audit
    import pane_log
    import term_bridge

    findings: list[dict[str, Any]] = []
    fake_tokens = (
        "-".join(("glpat", "1234567890abcdefghij")),
        "_".join(("ghp", "1234567890abcdefghijklmnopqrstuvwxyz")),
        "".join(("AKIA", "1234567890ABCDEF")),
    )
    for sep in ("\r", "\u2028", "\u2029"):
        for tok in fake_tokens:
            diff = f"diff --git a/x.py b/x.py\n@@ -0,0 +1,2 @@\n+ok{sep}{tok}\n"
            if not audit.secrets(diff, diff=True):
                findings.append(
                    make_finding(
                        oracle="security",
                        fixture="cli_security",
                        title=f"audit.secrets missed token obfuscated with {sep!r}",
                        summary="Secret scanner failed to detect synthetic token after non-LF line separator",
                        details=f"sep={sep!r}",
                        where="scripts/audit.py:secrets",
                        reproducible=True,
                        repro_cmd=_repro(seed, "cli_security"),
                    )
                )
                break

    bad_session_ids = ("-evil", "../sock", "mc-a;id", "mc-a$(id)", "mc-a`id`", "mc-a b", "mc-a\nb")
    for bad_id in bad_session_ids:
        if term_bridge.valid_session(bad_id) is not None:
            findings.append(
                make_finding(
                    oracle="security",
                    fixture="cli_security",
                    title=f"term_bridge.valid_session accepted {bad_id!r}",
                    summary=f"Unsafe session name accepted: {bad_id!r}",
                    details=f"session={bad_id!r}",
                    where="scripts/term_bridge.py:valid_session",
                    reproducible=True,
                    repro_cmd=_repro(seed, "cli_security"),
                )
            )
            break
    for bad_id in bad_session_ids:
        with contextlib.suppress(ValueError):
            pane_log.valid_session(bad_id)
            findings.append(
                make_finding(
                    oracle="security",
                    fixture="cli_security",
                    title=f"pane_log.valid_session accepted {bad_id!r}",
                    summary=f"Unsafe session name accepted: {bad_id!r}",
                    details=f"session={bad_id!r}",
                    where="scripts/pane_log.py:valid_session",
                    reproducible=True,
                    repro_cmd=_repro(seed, "cli_security"),
                )
            )
            break
    return findings


def fuzz_cli_security(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 4: Bare-PATH, precheck exit-code contracts and security boundaries."""
    with isolated_env(seed) as (home, _):
        findings = _fuzz_bare_path(home, seed)
        findings.extend(_fuzz_precheck_contracts(home, seed))
        findings.extend(_fuzz_branch_and_tar_security(home, seed))
        findings.extend(_fuzz_secret_and_session_security(seed))
        return findings


# ---------------------------------------------------------------------------
# Suite 5: Native Swift iOS / macOS workbench parser fuzz
# ---------------------------------------------------------------------------

def _fuzz_ios_helpers(home: Path, seed: int) -> list[dict[str, Any]]:
    try:
        import ios
    except ImportError:
        return []
    cases: list[tuple[str, Callable[..., Any], tuple[Any, ...]]] = []
    for raw_path in ("", ".", str(home / "a b" / "c"), str(home / ("x" * 120)), str(home / "u-\u202e-\U0001f680")):
        cases.append(("ios.py:workspace_slug", ios.workspace_slug, (raw_path,)))
        cases.append(("ios.py:canonical_ws_path", ios.canonical_ws_path, (raw_path,)))
    yml_dir = home / "ios-yml"
    yml_dir.mkdir(parents=True, exist_ok=True)
    yml_samples = (
        "",
        "name: Demo\ntargets:\n  App:\n    platform: iOS\n",
        "\x00\xff\xfe: bad\n\t\t:::malformed",
        "key:\n" + ("  sub: val\n" * 120),
    )
    for idx, content in enumerate(yml_samples):
        yp = yml_dir / f"p{idx}.yml"
        yp.write_text(content, encoding="utf-8", errors="replace")
        cases.append(("ios.py:_parse_project_yml", ios._parse_project_yml, (yp,)))
    proj = home / "ios-proj"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / ".greenlight.json").write_text("[]", encoding="utf-8")
    (proj / "project.yml").write_text(":::bad\n", encoding="utf-8")
    cases.append(("ios.py:is_ios_project", ios.is_ios_project, (proj,)))
    cases.append(("ios.py:inspect_project", ios.inspect_project, (proj,)))
    return _run_probe_cases(cases, "workbench", seed, "workbench")


def _fuzz_macos_helpers(home: Path, seed: int) -> list[dict[str, Any]]:
    try:
        import macos_app
    except ImportError:
        return []
    findings: list[dict[str, Any]] = []
    for bid in ("", "...", "-bad..id", "dev.greenlight.app", "a" * 180, "com.ex/\x00bad"):
        try:
            iso = macos_app.isolated_bundle_id(bid, "/worktrees/ws-1")
            if not macos_app._ISOLATED_BID_RE.fullmatch(iso):
                findings.append(
                    make_finding(
                        oracle="security",
                        fixture="workbench",
                        title=f"macos_app.isolated_bundle_id produced invalid bundle ID for {bid[:30]!r}",
                        summary=f"Output {iso!r} failed _ISOLATED_BID_RE validation",
                        details=f"input={bid!r} output={iso!r}",
                        where="scripts/macos_app.py:isolated_bundle_id",
                        reproducible=True,
                        repro_cmd=_repro(seed, "workbench"),
                    )
                )
                break
        except Exception as exc:
            where = _tb_where(exc, "scripts/macos_app.py:isolated_bundle_id")
            findings.append(
                make_finding(
                    oracle="python_exception",
                    fixture="workbench",
                    title=f"macos_app.isolated_bundle_id crashed: {type(exc).__name__}",
                    summary=str(exc)[:200],
                    details=f"input={bid!r}",
                    where=where,
                    reproducible=True,
                    repro_cmd=_repro(seed, "workbench"),
                )
            )
            break

    ent_dir = home / "ent-proj"
    ent_dir.mkdir(parents=True, exist_ok=True)
    (ent_dir / "bad.entitlements").write_bytes(b"\x00<not-xml")
    (ent_dir / "arr.entitlements").write_text(
        '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><array><string>x</string></array></plist>',
        encoding="utf-8",
    )
    risky_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0"><dict>'
        "<key>com.apple.security.cs.disable-library-validation</key><true/></dict></plist>"
    )
    (ent_dir / "risky.entitlements").write_text(risky_xml, encoding="utf-8")
    try:
        res = macos_app.audit_entitlements(ent_dir)
        issues = res.get("findings") if isinstance(res, dict) else []
        if not issues:
            findings.append(
                make_finding(
                    oracle="security",
                    fixture="workbench",
                    title="macos_app.audit_entitlements missed risky Hardened Runtime entitlement",
                    summary="disable-library-validation entitlement was not flagged",
                    details=f"result={res!r}",
                    where="scripts/macos_app.py:audit_entitlements",
                    reproducible=True,
                    repro_cmd=_repro(seed, "workbench"),
                )
            )
    except Exception as exc:
        where = _tb_where(exc, "scripts/macos_app.py:audit_entitlements")
        findings.append(
            make_finding(
                oracle="python_exception",
                fixture="workbench",
                title=f"macos_app.audit_entitlements crashed on malformed plist: {type(exc).__name__}",
                summary=str(exc)[:200],
                details=f"where={where}",
                where=where,
                reproducible=True,
                repro_cmd=_repro(seed, "workbench"),
            )
        )
    return findings


def fuzz_workbench(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 5: Pure iOS and macOS workbench parser & entitlement guard fuzz."""
    with isolated_env(seed) as (home, _):
        findings = _fuzz_ios_helpers(home, seed)
        findings.extend(_fuzz_macos_helpers(home, seed))
        return findings


# ---------------------------------------------------------------------------
# Suite 6: State files under lock contention (several processes, one home)
# ---------------------------------------------------------------------------

STATE_WORKERS, STATE_ROUNDS = 4, 3  # 12 notes on one card: under ws_state.CAPS["noted_decisions"], so none is dropped by design
STATE_TIMEOUT = 45.0
STATE_WORKER = "import fuzz_backend; fuzz_backend._state_worker({worker}, {seed})"  # tests put a broken lock in front
STATE_JSON = ("goals.json", "fullsend.json", "last_agent.json", "state/shared.json")
STATE_OWNER = {"goals.json": "ade_common.py:set_goal", "fullsend.json": "fullsend.py:set_member", "last_agent.json": "last_agent.py:note",
               "state/shared.json": "ws_state.py:update", "decisions.jsonl": "decisions.py:book",
               "journal.jsonl": "_gl/state_io.py:append_jsonl_locked"}


def _state_ops(home: Path, tag: str) -> list[Callable[[], Any]]:
    """One round of writes, each a read-modify-write of a file every worker shares."""
    import ade_common
    import decisions
    import fullsend
    import last_agent
    import ws_state
    from _gl import state_io

    path = str(home / "wt" / tag)

    def ask() -> None:
        with decisions.book() as recs:
            recs.append(decisions.record(f"Proceed with {tag}?", "ping", key=tag))

    def slot() -> None:
        with state_io.acquire_slot(home / "slots", max_slots=1, wait_secs=STATE_TIMEOUT, poll_secs=0.002):
            os.close(os.open(home / "slot-in-use", os.O_CREAT | os.O_EXCL))  # FileExistsError: two holders at once
            time.sleep(0.001)
            (home / "slot-in-use").unlink()

    return [
        ask,
        slot,
        lambda: ade_common.set_goal(path, tag),
        lambda: fullsend.set_member(path, tag, tag, True, wid=tag, branch=tag),
        lambda: last_agent.note({path: ("claude", None, int(time.time() * 1000))}),
        lambda: ws_state.update("shared", decision=tag),
        lambda: state_io.append_jsonl_locked(home / "journal.jsonl", {"tag": tag}),
    ]


def _meet(place: Path, worker: int) -> bool:
    """Wait until every worker reaches this step; False once one has died (its exit code says why)."""
    place.mkdir(parents=True, exist_ok=True)
    (place / str(worker)).touch()
    deadline = time.monotonic() + STATE_TIMEOUT  # nobody is left to kill this process if the fuzzer itself was
    while len(os.listdir(place)) < STATE_WORKERS:
        if (place.parent / "died").exists():
            return False
        if time.monotonic() > deadline:
            raise TimeoutError(f"the other writers never reached step {place.name}")
        time.sleep(0.0002)
    return True


def _state_worker(worker: int, seed: int) -> None:
    """A writer process: run every round in step with the others, then undo its first goal and member."""
    import ade_common
    import fullsend

    home = Path(os.environ["GREENLIGHT_HOME"])
    rng = random.Random(f"{seed}:{worker}")
    rounds = [_state_ops(home, f"w{worker}-r{i}") for i in range(STATE_ROUNDS)]
    replace = os.replace

    def slow_replace(src: Any, dst: Any, **kw: Any) -> None:
        time.sleep(rng.uniform(0.001, 0.005))  # between reading a file and swapping it: where an unlocked write loses another's
        replace(src, dst, **kw)

    os.replace = slow_replace
    together = True
    try:
        for i, ops in enumerate(rounds):
            random.Random(f"{seed}/{i}").shuffle(ops)  # the same order for every worker: they reach each file at once
            for j, op in enumerate(ops):
                together = together and _meet(home / "meet" / f"{i}-{j}", worker)
                op()
    except BaseException:
        (home / "meet" / "died").touch()
        raise
    first = str(home / "wt" / f"w{worker}-r0")
    ade_common.set_goal(first, "")
    fullsend.set_member(first, "", "", False)


def _torn_state(home: Path) -> str | None:
    """The first shared file a reader without a lock can't parse right now, else None. A journal's last line may still be
    on its way (an append that crosses a page isn't one step on Linux): readers skip a partial line, so only finished
    lines count here and `_state_problems` validates every line once writers finish."""
    for name in (*STATE_JSON, "decisions.jsonl"):
        try:
            text = (home / name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        try:
            for doc in text.split("\n")[:-1] if name.endswith(".jsonl") else [text]:
                json.loads(doc)
        except ValueError:
            return name
    return None


def _state_problems(home: Path) -> list[tuple[str, str]]:
    """(file, what's wrong) for every shared file that isn't exactly the sum of all the workers' writes."""
    every = sorted(f"w{w}-r{i}" for w in range(STATE_WORKERS) for i in range(STATE_ROUNDS))
    kept = [t for t in every if not t.endswith("-r0")]

    def doc(name: str) -> Any:
        return json.loads((home / name).read_text(encoding="utf-8"))

    def lines(name: str) -> list[Any]:
        return [json.loads(x) for x in (home / name).read_text(encoding="utf-8").splitlines()]

    def held(entries: dict[str, str]) -> list[str]:
        """Each worktree's tag; a wrong path or another worktree's value is spelled out, so it never matches."""
        return [tag if p == str(home / "wt" / tag) else f"{p} holding {tag}" for p, tag in entries.items()]

    checks: tuple[tuple[str, list[str], Callable[[], list[str]]], ...] = (
        ("goals.json", kept, lambda: held(doc("goals.json"))),
        ("fullsend.json", kept, lambda: held({p: m["name"] for p, m in doc("fullsend.json")["members"].items()})),
        ("last_agent.json", every, lambda: held({p: Path(p).name for p in doc("last_agent.json")})),
        ("state/shared.json", every, lambda: doc("state/shared.json")["noted_decisions"]),
        ("decisions.jsonl", every, lambda: [r["key"] for r in lines("decisions.jsonl")]),
        ("journal.jsonl", every, lambda: [r["tag"] for r in lines("journal.jsonl")]),
    )
    out = []
    for name, want, read in checks:
        try:
            got = sorted(read())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            out.append((name, f"unreadable after the run: {type(exc).__name__}"))
            continue
        if got != want:
            out.append((name, f"lost {sorted(set(want) - set(got))}, unexpected {sorted(set(got) - set(want))}, {len(got)}/{len(want)} entries"))
    return out


def _run_state_pass(home: Path, seed: int) -> list[tuple[str, str]]:
    """Start the writers, read the files while they run, then check what's left."""
    home.mkdir(parents=True)
    env = {**os.environ, "GREENLIGHT_HOME": str(home), "GREENLIGHT_MEMORY": str(home / "memory"), "GREENLIGHT_ME": "octo",
           "PYTHONPATH": str(SCRIPTS_DIR)}
    procs: list[subprocess.Popen[str]] = []
    torn: str | None = None
    problems: list[tuple[str, str]] = []
    deadline = time.monotonic() + STATE_TIMEOUT
    try:
        procs.extend(  # one at a time: when a later one can't start, `finally` still ends the earlier ones
            subprocess.Popen([sys.executable, "-c", STATE_WORKER.format(worker=w, seed=int(seed))],
                             env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            for w in range(STATE_WORKERS))
        while any(p.poll() is None for p in procs) and time.monotonic() < deadline:
            torn = torn or _torn_state(home)
            time.sleep(0.001)
        stuck = [w for w, p in enumerate(procs) if p.poll() is None]
        if stuck:
            problems.append(("locks", f"writers {stuck} still blocked after {STATE_TIMEOUT:.0f} s"))
    finally:
        for p in procs:
            if running := p.poll() is None:
                p.kill()
            err = p.communicate()[1]
            if p.returncode and not running:  # below zero: a signal ended it
                problems.append(("a writer process", (err.strip().splitlines() or [f"exit {p.returncode}"])[-1]))
    if torn:
        problems.append((torn, "a reader saw a half-written file"))
    return problems or _state_problems(home)


def fuzz_state_locks(seed: int = 0) -> list[dict[str, Any]]:
    """Suite 6: concurrent writers must lose no update, tear no file and never hold one slot twice."""
    with isolated_env(seed) as (home, _):
        problems = _run_state_pass(home / "pass-1", seed)
        again = {name for name, _ in _run_state_pass(home / "pass-2", seed)} if problems else set()
    return [
        make_finding(
            oracle="python_exception",
            fixture="state_locks",
            title=f"Concurrent writers break {name}",
            summary=f"{STATE_WORKERS} processes x {STATE_ROUNDS} rounds: {what}",
            details=f"{name}: {what}\nconfirmed_passes={'2/2' if name in again else '1/2'}",
            where=f"scripts/{STATE_OWNER.get(name, 'fuzz_backend.py:_state_worker')}",
            reproducible=name in again,
            repro_cmd=_repro(seed, "state_locks"),
        )
        for name, what in problems
    ]


# ---------------------------------------------------------------------------
# Suite 7: Shrinking property-based & finite-state model invariants
# ---------------------------------------------------------------------------

def fuzz_invariants(seed: int = 0, *, scale: str = "deep") -> list[dict[str, Any]]:
    """Suite 7: Deterministic shrinking property & FSM verification for evaluator, orchestrator/fullsend, and diag privacy."""
    import prop_suites

    reports = prop_suites.run_property_suites(seed=seed, scale=scale)
    return [
        prop_suites.report_to_finding(rep, seed=seed, make_finding_fn=make_finding)
        for rep in reports
        if not rep.passed
    ]


# ---------------------------------------------------------------------------
# Public entrypoint & CLI
# ---------------------------------------------------------------------------

SUITES: dict[str, Callable[[int], list[dict[str, Any]]]] = {
    "parsers": fuzz_parsers,
    "agent_state": fuzz_agent_state,
    "tmux_bridge": fuzz_tmux_bridge,
    "cli_security": fuzz_cli_security,
    "workbench": fuzz_workbench,
    "state_locks": fuzz_state_locks,
    "invariants": fuzz_invariants,
}
SMOKE_SUITES = ["state_locks", "parsers", "agent_state", "invariants"]  # seconds, and no tmux timing: safe to block a PR on
SMOKE_SEEDS = 3


def run_all(seed: int = 0, suites: list[str] | None = None) -> list[dict[str, Any]]:
    """Run all (or selected) isolated backend fuzz suites and return deduplicated findings."""
    selected = list(SUITES) if suites is None else [s for s in suites if s in SUITES]
    all_findings: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for name in selected:
        fn = SUITES[name]
        try:
            hits = fn(seed)
        except Exception as exc:
            where = _tb_where(exc, f"scripts/fuzz_backend.py:{name}")
            hits = [
                make_finding(
                    oracle="harness_error",
                    fixture=name,
                    title=f"Fuzz suite `{name}` raised {type(exc).__name__}",
                    summary=str(exc)[:200],
                    details=traceback.format_exc()[-1500:],
                    where=where,
                    reproducible=False,
                    repro_cmd=_repro(seed, name),
                )
            ]
        for f in hits:
            key = (str(f.get("oracle")), str(f.get("where")), str(f.get("title")))
            if key not in seen:
                seen.add(key)
                all_findings.append(f)
    return all_findings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic isolated backend fuzzer for Greenlight")
    ap.add_argument("--seed", type=int, default=0, help="Deterministic RNG seed (default: 0)")
    ap.add_argument("--suite", choices=sorted(SUITES), action="append", help="Run only named suite(s)")
    ap.add_argument("--smoke", action="store_true", help=f"Run {', '.join(SMOKE_SUITES)} on {SMOKE_SEEDS} seeds from --seed")
    ap.add_argument("--json", action="store_true", help="Print findings as JSON array")
    args = ap.parse_args(argv)
    suites = args.suite or (SMOKE_SUITES if args.smoke else None)
    with diag.span("fuzz_backend", seed=args.seed) as sp:
        findings = [f for i in range(SMOKE_SEEDS if args.smoke else 1) for f in run_all(seed=args.seed + i, suites=suites)]
        sp["findings"] = len(findings)
    if args.json:
        print(json.dumps(findings, indent=2))
    else:
        print(f"fuzz_backend: seed={args.seed} findings={len(findings)}")
        for f in findings:
            print(f"  [{f['oracle']}] ({f['fixture']}) {f['title']} @ {f['where']}")
    return 1 if findings else 0


if __name__ == "__main__":
    diag.install("fuzz_backend")
    sys.exit(main())
