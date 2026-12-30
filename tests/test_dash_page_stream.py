"""dash.py's stream leaves the radar's per-puck `overlaps` out (no app or page code reads them), and `dash.py page` times
its facts and any layout design in a `page` span that says why it designed again; with `--quick` the page's
facts never wait on the model, and one workspace's designer runs one at a time."""
from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dash  # noqa: E402
import diag  # noqa: E402

OVERLAPS = [{"ws": "two", "card": "two", "id": "w2", "branch": "b2", "mr": "!9", "step": "ci_green", "severity": "hunk_conflict",
             "n_files": 1, "n_hunk_files": 1, "files": [{"path": "a.py", "severity": "hunk_conflict", "lines": [[1, 9]]}]}]


def _events(kind):
    f = diag.path()
    return [e for e in map(json.loads, f.read_text().splitlines()) if e.get("kind") == kind] if f.exists() else []


# ---- the stream: no overlaps on the wire


def _snap(overlaps=OVERLAPS):
    pk = {"name": "ws", "state": "needs", "step": "ci_green", "owner": "agent", "sig": "s1",
          **({"overlaps": overlaps, "overlap_counts": {"hunk": 1, "file": 0}} if overlaps else {})}
    return {"ts": 1, "scanned": 1, "pucks": [pk, {"name": "plain", "state": "quiet", "step": "goal", "owner": "me"}], "trees": []}


def test_stream_frame_drops_overlaps_and_leaves_the_snapshot_alone(gl_home):
    s = _snap()
    orig = s["pucks"][0]
    with mock.patch.object(dash, "snapshot", return_value=s):
        out = dash._frame(False)
    assert [sorted(p) for p in out["pucks"]] == [["name", "owner", "sig", "state", "step"], ["name", "owner", "state", "step"]]
    assert all("overlaps" not in p and "overlap_counts" not in p for p in out["pucks"])
    assert out["pucks"][0]["sig"] == "s1"  # the page's sig still covers what it did
    assert orig is not out["pucks"][0] and orig["overlaps"] == OVERLAPS  # new dicts, not popped in place


def test_stream_frame_with_trees_drops_overlaps_too(gl_home):
    with mock.patch.object(dash, "live_agents", return_value={}), mock.patch.object(dash, "snapshot", return_value=_snap()), \
            mock.patch.object(dash, "trees_payload", return_value={"trees": []}):
        out = dash._frame(True)
    assert out["basement"] == {"trees": []} and all("overlaps" not in p for p in out["pucks"])


def test_an_overlap_only_change_moves_no_frame_rev(gl_home):
    """The radar's entries changing alone: the wire frame is the same, so the stream's digest (rev) holds."""
    with mock.patch.object(dash, "snapshot", return_value=_snap()):
        a = dash._frame(False)
    with mock.patch.object(dash, "snapshot", return_value=_snap(OVERLAPS * 2)):
        b = dash._frame(False)
    assert dash._frame_digest(a) == dash._frame_digest(b)
    st = dash._stream_state()
    assert dash._encode_delta_frame(a, st)["kind"] == "full"
    assert dash._encode_delta_frame(b, st)["kind"] == "heartbeat"


def test_snapshot_still_carries_overlaps_for_the_page_and_suggest(gl_home):
    row = {"id": "w1", "name": "ws", "path": "/nonexistent/ws", "project": "o/r", "goal": "g",
           "next": {"step": "ci_green", "owner": "agent", "action": "x"}, "agent": {"state": "none", "type": None, "last": ""},
           "mr": None, "overlaps": OVERLAPS}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    w = {"worktreeId": "w1", "displayName": "ws", "path": row["path"], "repo": "o/r", "branch": "refs/heads/b", "comment": "g",
         "agents": [{"state": "done", "updatedAt": 1}]}
    live = {"w1": (w, {"state": "done"})}
    pk = dash.snapshot(live=live)["pucks"][0]
    assert pk["overlaps"] == OVERLAPS and pk["overlap_counts"] == {"hunk": 1, "file": 0}
    with mock.patch.object(dash, "live_agents", return_value=live):
        wire = dash._frame(False)["pucks"][0]
    assert "overlaps" not in wire and "overlap_counts" not in wire and wire["sig"] == pk["sig"]


# ---- the page span: hit, miss, stale and what moved


def _puck(**over):
    p = {"name": "ws", "state": "needs", "step": "ci_green", "owner": "agent", "agent": {"state": "idle"},
         "mr": {"state": "opened", "verify": {"verdict": "fail", "stale": False, "round": 1}}}
    return p | over


LAYOUT = {"puck": None, "tiles": [], "wide": None}


def _page(puck, design=None, **kw):
    d = mock.patch.object(dash, "design", **({"side_effect": design} if design else {"return_value": LAYOUT}))
    with mock.patch.object(dash, "facts", return_value={"puck": puck}), d as m:
        out = dash.page("ws", **kw)
    return out, m.call_count, _events("page")[-1]


def _cache_file():
    return dash.DASH / "pages" / "ws.json"


def test_sig_is_unchanged_by_naming_its_parts(gl_home):
    """sig() hashes the same list it did before sig_parts: every cached page stays current across the upgrade."""
    p = {"state": "needs", "step": "ci_green", "owner": "agent", "agent": {"state": "idle"},
         "mr": {"state": "opened", "verify": {"verdict": "fail", "stale": False, "round": 2}}, "attempts": {"count": 3, "stuck": True}}
    assert dash.sig(p) == "acbab86d0ec6"
    assert dash.sig({"state": "quiet", "step": "goal", "owner": "me", "agent": {"state": "none"}, "mr": None}) == "8109a1712fa9"
    assert len(dash.sig_parts(p)) == len(dash.SIG_FIELDS)


def test_page_miss_designs_and_keeps_the_sig_parts(gl_home):
    out, calls, ev = _page(_puck())
    assert calls == 1 and out["layout"] == LAYOUT and "parts" not in out and "at" not in out  # the reply is what it was
    assert json.loads(_cache_file().read_text())["parts"] == dash.page_parts(_puck())
    assert (ev["op"], ev["changed"], ev["ok"]) == ("miss", "none", True) and "dropped" not in ev and "ws_h" in ev
    assert isinstance(ev["facts_secs"], int | float) and isinstance(ev["design_secs"], int | float)


def test_page_hit_never_designs(gl_home):
    _page(_puck())
    out, calls, ev = _page(_puck())
    assert calls == 0 and out["layout"] == LAYOUT
    assert ev["op"] == "hit" and "changed" not in ev and "design_secs" not in ev and isinstance(ev["facts_secs"], int | float)


@pytest.mark.parametrize(("over", "changed"), [
    ({"step": "review"}, "step"),
    ({"step": "review", "state": "working"}, "step"),
    ({"mr": {"state": "merged", "verify": {"verdict": "fail", "stale": False, "round": 1}}}, "mr"),
    ({"mr": {"state": "opened", "verify": {"verdict": "pass", "stale": False, "round": 2}}}, "verdict+round"),
    ({"mr": {"state": "opened", "verify": {"verdict": "fail", "stale": True, "round": 1}}}, "stale"),
    ({"attempts": {"count": 2, "stuck": True}}, "attempts+stuck"),
])
def test_page_stale_names_what_moved(gl_home, over, changed):
    _page(_puck())
    _, calls, ev = _page(_puck(**over))
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", changed) and "dropped" not in ev


def test_page_sigs_is_page_key_page_parts_and_sig_from_one_build():
    """page() and _redesign() take the key, parts and whole sig from one sig_parts(): the same values as the three helpers."""
    built = mock.Mock(wraps=dash.sig_parts)
    for p in (_puck(), _puck(step="review", agent={"state": "working"}), _puck(mr=None, attempts={"count": 2, "stuck": True})):
        want = (dash.page_key(p), dash.page_parts(p), dash.sig(p))
        built.reset_mock()
        with mock.patch.object(dash, "sig_parts", built):
            got = dash.page_sigs(p)
        assert got == want and built.call_count == 1


@pytest.mark.parametrize("over", [
    {"state": "working"},
    {"agent": {"state": "working"}},
    {"state": "raised", "owner": "me"},
    {"state": "working", "owner": "working", "agent": {"state": "working"}},
])
def test_an_agent_turn_or_owner_change_keeps_the_layout(gl_home, over):
    """page-sig-too-broad: the agent's working/idle, the owner and the puck state they lift aren't in the layout's key
    (Insights never show them), so they neither redesign nor mark a quick reply stale. The board's sig still moves."""
    plain, _, _ = _page(_puck())
    assert dash.sig(_puck(**over)) != dash.sig(_puck()) and dash.page_key(_puck(**over)) == dash.page_key(_puck())
    out, calls, ev = _page(_puck(**over))
    assert calls == 0 and ev["op"] == "hit" and out["layout"] == LAYOUT and out["designed"] == plain["designed"]
    out, calls, ev = _page(_puck(**over), quick=True)
    assert calls == 0 and "stale" not in out and ev["op"] == "hit" and "result" not in ev


def test_an_mr_only_move_is_a_quick_hit(gl_home):
    """The page's facts-only refetch (dashboard.html factsOf): CI failing as the agent takes it from CI, a push, an approval,
    a thread, conflicts. None is in the layout's key, so the quick ask the page sends for it never runs the model."""
    mr = {"state": "opened", "verify": {"verdict": "fail", "stale": False, "round": 1}, "pipeline": "running", "sha": "aaa111",
          "threads": 0, "approvals": 0, "conflicts": False}
    _page(_puck(owner="ci", state="working", mr=mr))
    for over in ({"pipeline": "failed"}, {"pipeline": "running", "sha": "bbb222"}, {"approvals": 1}, {"threads": 2}, {"conflicts": True}):
        mr = mr | over
        out, calls, ev = _page(_puck(owner="agent", state="queued", mr=mr), quick=True)
        assert calls == 0 and "stale" not in out and ev["op"] == "hit", over


def test_redesigns_over_agent_turns_only_on_a_step(gl_home):
    """A run of agent turns (working, idle, working, raised to me, back) then one step: one design for the first open, one
    for the step; the turns between cost nothing."""
    seq = [_puck(), _puck(state="working", owner="working", agent={"state": "working"}), _puck(),
           _puck(state="working", agent={"state": "working"}), _puck(state="raised", owner="me"), _puck(state="queued"),
           _puck(step="review"), _puck(step="review", state="working", agent={"state": "working"})]
    calls = sum(_page(p)[1] for p in seq)
    assert calls == 2


def test_page_stale_on_fresh_a_new_version_or_an_old_entry(gl_home):
    _page(_puck())
    assert _page(_puck(), fresh=True)[2]["changed"] == "fresh"
    c = json.loads(_cache_file().read_text())
    _cache_file().write_text(json.dumps(c | {"v": dash.PAGE_V - 1}))
    assert _page(_puck())[2]["changed"] == "v"
    _cache_file().write_text(json.dumps({k: v for k, v in c.items() if k not in ("parts", "key")} | {"sig": "older"}))  # from before `parts`
    _, calls, ev = _page(_puck())
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", "unknown")


def test_page_designer_failure_keeps_the_layout_and_is_timed(gl_home):
    _page(_puck())
    out, calls, ev = _page(_puck(step="review"), design=RuntimeError("out of tokens"))
    assert calls == 1 and out["layout"] == LAYOUT and "designer failed" in out["error"] and "parts" not in out
    assert (ev["op"], ev["changed"], ev["result"]) == ("stale", "step", "failed") and isinstance(ev["design_secs"], int | float)
    assert not any(isinstance(v, str) and "tokens" in v for v in ev.values())  # no free text


def test_page_change_without_a_layout_is_a_miss(gl_home):
    s, parts = dash.page_key(_puck()), dash.page_parts(_puck())
    assert dash.page_change({}, s, parts) == ("miss", "none")
    assert dash.page_change({"v": dash.PAGE_V, "key": s}, s, parts) == ("hit", None)  # a match needs no layout check
    assert dash.page_change({"v": dash.PAGE_V, "key": "x", "layout": "junk"}, s, parts) == ("miss", "none")
    assert dash.page_change({"v": dash.PAGE_V, "key": "x", "layout": LAYOUT, "parts": parts}, s, parts) == ("stale", "unknown")
    assert dash.page_change({"v": dash.PAGE_V, "key": "x", "layout": LAYOUT, "parts": parts[:3]}, s, parts) == ("stale", "unknown")


def test_a_deployed_entry_with_only_a_sig_stays_current_until_its_puck_moves(gl_home):
    """Pages cached before `parts` and page_key are {v, sig, designed, layout}: one whose sig still matches the puck's whole
    sig is a hit (and `built`), so the upgrade redesigns nothing until that workspace moves; then only a layout field moving
    redesigns it, once, under the new key."""
    _cache_file().parent.mkdir(parents=True, exist_ok=True)
    _cache_file().write_text(json.dumps({"v": dash.PAGE_V, "sig": dash.sig(_puck()), "designed": 5, "layout": LAYOUT}))
    k, parts = dash.page_key(_puck()), dash.page_parts(_puck())
    assert dash.page_change(dash.cached_page("ws"), k, parts, whole=dash.sig(_puck())) == ("hit", None)
    assert dash.page_change(dash.cached_page("ws"), k, parts)[0] == "stale"  # no whole sig given: not known current
    out, calls, ev = _page(_puck())
    assert calls == 0 and ev["op"] == "hit" and out["designed"] == 5
    out, calls, ev = _page(_puck(step="review"))
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", "unknown")
    assert json.loads(_cache_file().read_text())["key"] == dash.page_key(_puck(step="review"))
    _, calls, _ = _page(_puck(step="review", state="working", agent={"state": "working"}))
    assert calls == 0


def test_an_entry_from_before_the_page_key_is_read_through_its_sig_parts(gl_home):
    """A layout cached under the whole sig (SIG_FIELDS parts, no key) stays current when only the agent or owner moved since,
    so the upgrade doesn't redesign every page at once; one whose step moved is stale, and says so."""
    legacy = {"v": dash.PAGE_V, "sig": dash.sig(_puck()), "parts": dash.sig_parts(_puck()), "designed": 5, "layout": LAYOUT}
    _cache_file().parent.mkdir(parents=True, exist_ok=True)
    _cache_file().write_text(json.dumps(legacy))
    out, calls, ev = _page(_puck(state="working", owner="working", agent={"state": "working"}))
    assert calls == 0 and ev["op"] == "hit" and out["designed"] == 5
    out, calls, ev = _page(_puck(step="review"))
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", "step")
    c = json.loads(_cache_file().read_text())
    assert c["key"] == dash.page_key(_puck(step="review")) and c["parts"] == dash.page_parts(_puck(step="review"))
    assert len(c["parts"]) == len(dash.PAGE_FIELDS)


# ---- quick (stale-while-revalidate) and the per-workspace single flight


def test_quick_stale_returns_the_cached_layout_without_the_model(gl_home):
    _page(_puck())
    designed = json.loads(_cache_file().read_text())["designed"]
    out, calls, ev = _page(_puck(step="review"), quick=True)
    assert calls == 0 and out["stale"] is True and out["layout"] == LAYOUT and out["designed"] == designed
    assert out["facts"] == {"puck": _puck(step="review")} and "parts" not in out
    assert (ev["op"], ev["changed"], ev["result"]) == ("stale", "step", "deferred") and "design_secs" not in ev
    assert json.loads(_cache_file().read_text())["key"] == dash.page_key(_puck())  # the cache waits for the real designer
    out, calls, _ = _page(_puck(step="review"))  # the follow-up without quick designs it
    assert calls == 1 and "stale" not in out


def test_quick_miss_has_facts_and_no_layout(gl_home):
    out, calls, ev = _page(_puck(), quick=True)
    assert calls == 0 and out["stale"] is True and "layout" not in out and out["facts"] == {"puck": _puck()}
    assert (ev["op"], ev["result"]) == ("miss", "deferred") and not _cache_file().exists()


def test_quick_hit_is_the_plain_reply(gl_home):
    plain, _, _ = _page(_puck())
    out, calls, ev = _page(_puck(), quick=True)
    assert calls == 0 and out == plain and ev["op"] == "hit" and "result" not in ev


def test_a_run_that_waited_uses_the_layout_designed_meanwhile(gl_home, monkeypatch):
    """Another run (the app's background build) designed this sig while this one waited on the lock: no second model run."""
    @contextlib.contextmanager
    def other_run_finished(name, wait=None):
        dash._write_json(_cache_file(), {"v": dash.PAGE_V, "key": dash.page_key(_puck()), "parts": dash.page_parts(_puck()),
                                         "designed": 7, "layout": LAYOUT})
        yield True
    monkeypatch.setattr(dash, "_page_lock", other_run_finished)
    out, calls, ev = _page(_puck())
    assert calls == 0 and out["designed"] == 7 and (ev["op"], ev["result"]) == ("miss", "shared") and "design_secs" not in ev
    _, calls, ev = _page(_puck(), fresh=True)  # the Refresh button asks for a new pick even so
    assert calls == 1 and "result" not in ev


def test_a_held_lock_returns_the_cached_layout_stale_after_the_wait(gl_home, monkeypatch):
    _page(_puck())
    monkeypatch.setattr(dash, "PAGE_LOCK_WAIT", 0)
    with dash._page_lock("ws") as held:  # another run is designing this workspace
        assert held is True
        out, calls, ev = _page(_puck(step="review"))
    # stale: the page shows "updating…" and asks again, not the old layout as if it were the new one's
    assert calls == 0 and out["layout"] == LAYOUT and out["stale"] is True and "error" not in out
    assert (ev["op"], ev["result"]) == ("stale", "busy") and isinstance(ev["lock_secs"], int | float)
    _, calls, _ = _page(_puck(step="review"))  # released: the next run designs
    assert calls == 1


def test_page_lock_is_per_workspace_and_released(gl_home):
    with dash._page_lock("ws", wait=0) as a, dash._page_lock("other", wait=0) as b:
        assert a is True and b is True
        with dash._page_lock("ws", wait=0) as c:
            assert c is False
    with dash._page_lock("ws", wait=0) as d:
        assert d is True


def test_no_lock_file_still_designs(gl_home, monkeypatch):
    """A lock file that can't be made (a read-only state dir) never costs the page its facts or its layout."""
    real_open = dash.Path.open

    def no_lock(self, *a, **k):
        if self.suffix == ".lock":
            raise PermissionError("read-only")
        return real_open(self, *a, **k)
    monkeypatch.setattr(dash.Path, "open", no_lock)
    with dash._page_lock("ws", wait=0) as held:
        assert held is True
    out, calls, ev = _page(_puck())
    assert calls == 1 and out["layout"] == LAYOUT and "error" not in out and ev["op"] == "miss" and "result" not in ev


def test_cli_passes_quick(gl_home, monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(dash, "page", lambda name, fresh, quick, **kw: seen.update(name=name, fresh=fresh, quick=quick) or {"name": name})
    dash._cli_named_ws(["page", "ws", "--quick", "--model", "m1"])
    assert seen == {"name": "ws", "fresh": False, "quick": True}
    dash._cli_named_ws(["page", "ws"])
    assert seen == {"name": "ws", "fresh": False, "quick": False}


# ---- ordering: an older run never overwrites a newer layout; a real single flight; a cancel doesn't lose the design


def test_a_run_with_older_facts_never_overwrites_a_newer_layout(gl_home, monkeypatch):
    """This run's facts are older than the layout another run wrote while this one waited on the lock (the app's build saw
    the step move on): it keeps that layout rather than designing from what it saw."""
    newer = {"v": dash.PAGE_V, "key": dash.page_key(_puck(step="merge")), "parts": dash.page_parts(_puck(step="merge")),
             "at": dash.time.time() + 60, "designed": 9, "layout": LAYOUT | {"wide": None, "tiles": [{"widget": "note"}]}}

    @contextlib.contextmanager
    def newer_run_finished(name, wait=None):
        dash._write_json(_cache_file(), newer)
        yield True
    monkeypatch.setattr(dash, "_page_lock", newer_run_finished)
    out, calls, ev = _page(_puck(step="review"))
    assert calls == 0 and out["designed"] == 9 and (ev["op"], ev["result"]) == ("miss", "shared")
    assert json.loads(_cache_file().read_text()) == newer and "at" not in out
    newer["at"] = 0  # a layout from facts older than this run's: designed again over it
    _, calls, ev = _page(_puck(step="review"))
    assert calls == 1 and json.loads(_cache_file().read_text())["key"] == dash.page_key(_puck(step="review"))
    _, calls, _ = _page(_puck(step="review"), fresh=True)  # the Refresh button designs whatever the cache holds
    assert calls == 1


def test_two_runs_at_once_design_once(gl_home):
    """The real lock (flock on pages/<ws>.lock), two runs at once (an open page's follow-up and the app's build): one model
    run, and the other uses its layout."""
    import threading
    started, calls = threading.Event(), []

    def slow_design(f, **kw):
        calls.append(1)
        started.set()
        dash.time.sleep(0.6)
        return LAYOUT
    outs = []
    with mock.patch.object(dash, "facts", return_value={"puck": _puck()}), mock.patch.object(dash, "design", side_effect=slow_design):
        a = threading.Thread(target=lambda: outs.append(dash.page("ws")))
        a.start()
        assert started.wait(5)
        b = threading.Thread(target=lambda: outs.append(dash.page("ws")))
        b.start()
        a.join(10)
        b.join(10)
    assert len(calls) == 1 and len(outs) == 2 and outs[0]["designed"] == outs[1]["designed"]
    assert sorted(e.get("result", "-") for e in _events("page")) == ["-", "shared"]


_CANCEL_CHILD = """
import json, sys, time
from unittest import mock
sys.path.insert(0, sys.argv[1])
import dash
mark = sys.argv[2]
def design(f, **kw):
    open(mark, "w").close()
    time.sleep(1.0)
    return {"puck": None, "tiles": [], "wide": None}
with mock.patch.object(dash, "facts", return_value={"puck": json.loads(sys.argv[3])}), mock.patch.object(dash, "design", design):
    dash._cli_named_ws(["page", "ws"])
"""


def test_a_cancelled_rpc_still_writes_the_layout(gl_home, tmp_path):
    """The app terminates the page RPC a newer post supersedes (#482): SIGTERM lands on the designing process (a local login
    shell execs it). The model's answer still reaches the cache, so the next ask is a hit, not another model run."""
    import os
    import signal
    import subprocess
    mark = tmp_path / "designing"
    child = subprocess.Popen([sys.executable, "-c", _CANCEL_CHILD, str(ROOT / "scripts"), str(mark), json.dumps(_puck())],
                             env={**os.environ, "GREENLIGHT_HOME": str(gl_home)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for _ in range(200):
            if mark.exists() or child.poll() is not None:
                break
            dash.time.sleep(0.05)
        assert mark.exists(), child.stderr.read().decode() if child.poll() is not None else "never designed"
        child.send_signal(signal.SIGTERM)
        child.stdout.close()  # the app's end of the pipe goes too
        rc = child.wait(15)
    finally:
        if child.poll() is None:
            child.kill()
    assert rc == 0, child.stderr.read().decode()
    assert json.loads(_cache_file().read_text())["key"] == dash.page_key(_puck())
    assert not [e for e in _events("dash_error") + _events("uncaught")]  # a gone reader is no error


def test_the_design_guard_restores_the_signal_handlers(gl_home):
    """Held while designing, back after; and the model's CLI (a child) still dies on a stop: SIG_IGN would pass on to it."""
    import signal
    import subprocess
    before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
    seen = []

    def design(f, **kw):
        child = subprocess.run([sys.executable, "-c", "import signal; print(int(signal.getsignal(signal.SIGTERM)), int(signal.getsignal(signal.SIGHUP)))"],
                               capture_output=True, text=True, check=True)
        seen.append((signal.getsignal(signal.SIGTERM), child.stdout.split()))
        return LAYOUT
    _page(_puck(), design=design)
    assert seen == [(dash._hold_signal, [str(int(signal.SIG_DFL))] * 2)]
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


def test_snapshot_built_holds_across_an_agent_turn(gl_home):
    """The app queues a page build for a puck that isn't `built`: an agent's turn leaves a layout current, a step doesn't."""
    row = {"id": "w1", "name": "ws", "path": "/nonexistent/ws", "project": "o/r", "goal": "g",
           "next": {"step": "ci_green", "owner": "agent", "action": "x"}, "agent": {"state": "none", "type": None, "last": ""}, "mr": None}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    w = {"worktreeId": "w1", "displayName": "ws", "path": row["path"], "repo": "o/r", "branch": "refs/heads/b", "comment": "g",
         "agents": [{"state": "done", "updatedAt": 1}]}

    def puck(state):
        return dash.snapshot(live={"w1": (w, {"state": state})})["pucks"][0]
    idle = puck("done")
    assert idle["built"] is False
    dash._write_json(_cache_file(), {"v": dash.PAGE_V, "sig": idle["sig"], "designed": 5, "layout": LAYOUT})  # as deployed
    assert puck("done")["built"] is True
    dash._write_json(_cache_file(), {"v": dash.PAGE_V, "key": dash.page_key(idle), "parts": dash.page_parts(idle), "layout": LAYOUT})
    assert puck("done")["built"] is True
    busy = puck("working")
    assert busy["agent"]["state"] == "working" and busy["sig"] != idle["sig"] and busy["built"] is True
    row["next"]["step"] = "review"
    (gl_home / "last.json").write_text(json.dumps({"ts": 2, "rows": [row]}))
    assert puck("done")["built"] is False


# ---- quick page open: single-workspace cached/local facts, bounded subprocesses, no live forge


def _init_git_repo(repo: Path, remote_url: str) -> None:
    import subprocess

    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", remote_url], check=True)
    (repo / "README.md").write_text("init\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)


def _quick_row(path: str, name: str, *, project: str = "acme/demo", iid: int = 7, said: str = "") -> dict:
    return {
        "id": path,
        "name": name,
        "path": path,
        "project": project,
        "forge": "github",
        "goal": f"Goal for {name}",
        "mr": {
            "iid": iid,
            "ref": f"#{iid}",
            "forge": "github",
            "web_url": f"https://github.com/{project}/pull/{iid}",
            "title": f"Fix {name}",
            "role": "author",
            "draft": False,
            "author": "octo",
            "state": "opened",
            "pipeline": "success",
            "pipeline_url": f"https://github.com/{project}/actions/runs/{iid}",
            "conflicts": False,
            "threads": 2,
            "threads_total": 3,
            "approvals": 1,
            "approvals_required": 1,
            "approved_by": ["rev1"],
            "mergeable": True,
            "source_branch": f"feat-{name}",
            "target_branch": "main",
            "labels": ["bug", "fast"],
            "milestone": "v1.0",
            "sha": "abc1234",
            "updated_at": "2026-12-29T12:00:00Z",
        },
        "next": {"step": "merge", "owner": "me", "action": "approved and mergeable"},
        "agent": {
            "state": "done",
            "type": "claude",
            "last": (said or "All checks pass.")[-400:],
            **({"said": said} if said else {}),
        },
    }


def test_page_quick_skips_fleet_scan_and_live_forge_calls(gl_home, tmp_path, monkeypatch):
    """dash.py page --quick stays local to one workspace: no fleet live_agents/ps/lsof/tmux and no live forge calls."""
    import os
    import subprocess
    from dash_rpc import page_design, snapshot as snap_mod

    repo_a, repo_b = tmp_path / "repo-a", tmp_path / "repo-b"
    _init_git_repo(repo_a, "https://github.com/acme/demo.git")
    _init_git_repo(repo_b, "https://github.com/acme/other.git")
    (gl_home / "repos.json").write_text(json.dumps([str(repo_a.resolve()), str(repo_b.resolve())]))
    (gl_home / "imported.json").write_text("{}")

    rows = []
    wt_paths = {}
    long_said = "First paragraph of agent output. " * 20 + "Final summary line."
    for i in range(1, 13):
        name = f"wt-{i:02d}"
        repo = repo_a if i <= 8 else repo_b
        project = "acme/demo" if i <= 8 else "acme/other"
        wt = tmp_path / name
        subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", f"feat-{name}", str(wt)], check=True)
        (wt / "README.md").write_text(f"change {i}\n")
        subprocess.run(["git", "-C", str(wt), "add", "README.md"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-qm", f"commit for {name}"], check=True)
        p = str(wt.resolve())
        wt_paths[name] = p
        rows.append(_quick_row(p, name, project=project, iid=i, said=long_said if name == "wt-01" else ""))

    wt01 = wt_paths["wt-01"]
    shot = gl_home / "verify" / "shot.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    # Minimal 1x1 PNG bytes so _verify_thumbs and dashboard_thumbs produce a valid data_uri
    shot.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
        b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    rows[0]["mr"]["verify"] = {"verdict": "pass", "phase": "pass", "sha": "abc1234", "screenshots": [str(shot)]}
    (gl_home / "verify.json").write_text(json.dumps({
        "acme/demo#1": {"verdict": "pass", "phase": "pass", "sha": "abc1234", "screenshots": [str(shot)]},
    }))
    (gl_home / "last.json").write_text(json.dumps({"ts": 1767000000, "rows": rows}))
    (gl_home / "goals.json").write_text(json.dumps({wt01: "Updated live goal"}))
    card = dash.ws_state.path("wt-01")
    card.parent.mkdir(parents=True, exist_ok=True)
    card.write_text(json.dumps({"ws": "wt-01", "id": wt01, "failed_approaches": ["tried old approach"]}))
    hist = dash.greenlight.history_file("wt-01")
    hist.parent.mkdir(parents=True, exist_ok=True)
    hist.write_text("- 2026-12-29 12:00 opened PR\n")
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})

    cmds: list[list[str]] = []
    orig_run = subprocess.run

    def traced_run(cmd, *a, **kw):
        cmds.append([str(c) for c in cmd] if isinstance(cmd, list | tuple) else [str(cmd)])
        return orig_run(cmd, *a, **kw)

    with (
        mock.patch.object(subprocess, "run", side_effect=traced_run),
        mock.patch.object(snap_mod, "live_agents", side_effect=AssertionError("quick must not run fleet live_agents")),
        mock.patch.object(page_design, "mr_facts", side_effect=AssertionError("quick must not call live mr_facts")),
    ):
        out = dash.page("wt-01", quick=True, path=wt01)

    exes = [os.path.basename(c[0]) for c in cmds]
    assert len(cmds) <= 3, f"expected <=3 O(1) git subprocesses for quick page, got {len(cmds)}: {cmds}"
    assert all(e == "git" for e in exes), cmds
    assert not any(str(repo_b.resolve()) in arg for c in cmds for arg in c), f"touched unrelated repo: {cmds}"
    assert not any("worktree" in c or "--numstat" in c for c in cmds), cmds

    f = out["facts"]
    assert f["puck"]["name"] == "wt-01" and f["puck"]["path"] == wt01
    assert f["puck"]["goal_live"] == "Updated live goal"
    assert f["puck"]["agent"]["last"] == long_said
    assert f["puck"]["mr"]["verify"]["thumbs"]
    assert f["verify"]["thumbs"]
    assert f["failed_approaches"] == ["tried old approach"]
    assert any("opened PR" in e["text"] for e in f["history"])
    assert any("commit for wt-01" in c["subject"] for c in f["git"]["commits"])
    assert f["git"]["files"] == []
    assert f["mr_live"] == {
        "pipeline": "success",
        "pipeline_url": "https://github.com/acme/demo/actions/runs/1",
        "jobs": [],
        "unresolved": 2,
        "approved_by": ["rev1"],
        "conflicts": False,
        "milestone": "v1.0",
        "updated": "2026-12-29T12:00:00Z",
        "labels": ["bug", "fast"],
    }

    # Non-quick page still calls live mr_facts and includes numstat files
    live = {
        r["id"]: (
            {"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "repo": "demo", "branch": f"refs/heads/feat-{r['name']}", "comment": r["goal"], "agents": []},
            {},
        )
        for r in rows
    }
    live_mr = {"pipeline": "success", "jobs": [{"name": "lint", "stage": "test", "status": "success"}]}
    with (
        mock.patch.object(dash, "live_agents", return_value=live),
        mock.patch.object(dash, "mr_facts", return_value=live_mr) as mr_mock,
        mock.patch.object(dash, "design", return_value=LAYOUT),
    ):
        full_out = dash.page("wt-01", quick=False, path=wt01)
    assert mr_mock.call_count == 1
    assert full_out["facts"]["mr_live"] == live_mr
    assert full_out["facts"]["git"]["files"]


def test_page_quick_handles_twins_board_sample_and_fallbacks(gl_home, tmp_path, monkeypatch):
    """Same-name twins keep distinct page_ids, fresh board-agents.json overlays state, and missing/deleted rows fall back."""
    import time
    from dash_rpc import snapshot as snap_mod

    pa, pb = tmp_path / "repo-a" / "twin", tmp_path / "repo-b" / "twin"
    pa.mkdir(parents=True)
    pb.mkdir(parents=True)
    rows = [
        _quick_row(str(pa), "twin", project="acme/a", iid=1),
        _quick_row(str(pb), "twin", project="acme/b", iid=2),
    ]
    (gl_home / "last.json").write_text(json.dumps({"ts": 1767000000, "rows": rows}))
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {"acme/a": (time.monotonic(), ""), "acme/b": (time.monotonic(), "")})

    # Fresh board-agents.json overlays agent state for pb without running live_agents
    board_agents = dash.DASH / "board-agents.json"
    board_agents.parent.mkdir(parents=True, exist_ok=True)
    sock = dash.os.environ.get("GREENLIGHT_TMUX_SOCKET") or "greenlight"
    board_agents.write_text(json.dumps({
        "observed": time.time(),
        "socket": sock,
        "rows": {
            str(pb): {
                "path": str(pb),
                "displayName": "twin",
                "repo": "b",
                "branch": "refs/heads/feat-twin",
                "comment": "Live twin goal",
                "agents": [{"state": "working"}],
            }
        },
    }))

    with mock.patch.object(snap_mod, "live_agents", side_effect=AssertionError("quick twin with path must not call live_agents")):
        out = dash.page("twin", quick=True, path=str(pb))
    puck = out["facts"]["puck"]
    assert puck["path"] == str(pb)
    assert puck["page_id"] == f"twin@{dash.ws_state.digest(str(pb))}"
    assert puck["agent"]["state"] == "working"
    assert puck["goal_live"] == "Live twin goal"
    assert "failed_approaches" not in out["facts"]

    # Ambiguous twin without path falls back to snapshot
    fallback = mock.Mock(return_value={"pucks": [puck]})
    with mock.patch.object(dash, "snapshot", fallback):
        dash.page("twin", quick=True)
    assert fallback.call_count == 1

    # Deleted worktree on disk falls back to snapshot -> SystemExit
    pb.rmdir()
    with mock.patch.object(snap_mod, "live_agents", return_value={}), pytest.raises(SystemExit):
        dash.page("twin", quick=True, path=str(pb))

    # Unknown workspace (not in last.json) falls back to snapshot
    with mock.patch.object(snap_mod, "live_agents", return_value={}), pytest.raises(SystemExit):
        dash.page("brand-new", quick=True)
