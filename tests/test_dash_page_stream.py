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
            mock.patch.object(dash.ade, "is_native", return_value=False), \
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
    assert calls == 1 and out["layout"] == LAYOUT and "parts" not in out  # the reply is what it was
    assert json.loads(_cache_file().read_text())["parts"] == dash.sig_parts(_puck())
    assert (ev["op"], ev["changed"], ev["ok"]) == ("miss", "none", True) and "dropped" not in ev and "ws_h" in ev
    assert isinstance(ev["facts_secs"], int | float) and isinstance(ev["design_secs"], int | float)


def test_page_hit_never_designs(gl_home):
    _page(_puck())
    out, calls, ev = _page(_puck())
    assert calls == 0 and out["layout"] == LAYOUT
    assert ev["op"] == "hit" and "changed" not in ev and "design_secs" not in ev and isinstance(ev["facts_secs"], int | float)


@pytest.mark.parametrize(("over", "changed"), [
    ({"state": "working"}, "state"),
    ({"agent": {"state": "working"}}, "agent"),
    ({"state": "raised", "owner": "me"}, "state+owner"),
    ({"mr": {"state": "opened", "verify": {"verdict": "pass", "stale": False, "round": 2}}}, "verdict+round"),
    ({"attempts": {"count": 2, "stuck": True}}, "attempts+stuck"),
])
def test_page_stale_names_what_moved(gl_home, over, changed):
    _page(_puck())
    _, calls, ev = _page(_puck(**over))
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", changed) and "dropped" not in ev


def test_page_stale_on_fresh_a_new_version_or_an_old_entry(gl_home):
    _page(_puck())
    assert _page(_puck(), fresh=True)[2]["changed"] == "fresh"
    c = json.loads(_cache_file().read_text())
    _cache_file().write_text(json.dumps(c | {"v": dash.PAGE_V - 1}))
    assert _page(_puck())[2]["changed"] == "v"
    _cache_file().write_text(json.dumps({k: v for k, v in c.items() if k != "parts"} | {"sig": "older"}))  # from before `parts`
    _, calls, ev = _page(_puck())
    assert calls == 1 and (ev["op"], ev["changed"]) == ("stale", "unknown")


def test_page_designer_failure_keeps_the_layout_and_is_timed(gl_home):
    _page(_puck())
    out, calls, ev = _page(_puck(state="working"), design=RuntimeError("out of tokens"))
    assert calls == 1 and out["layout"] == LAYOUT and "designer failed" in out["error"] and "parts" not in out
    assert (ev["op"], ev["changed"], ev["result"]) == ("stale", "state", "failed") and isinstance(ev["design_secs"], int | float)
    assert not any(isinstance(v, str) and "tokens" in v for v in ev.values())  # no free text


def test_page_change_without_a_layout_is_a_miss(gl_home):
    s, parts = dash.sig(_puck()), dash.sig_parts(_puck())
    assert dash.page_change({}, s, parts) == ("miss", "none")
    assert dash.page_change({"v": dash.PAGE_V, "sig": s}, s, parts) == ("hit", None)  # a match needs no layout check
    assert dash.page_change({"v": dash.PAGE_V, "sig": "x", "layout": "junk"}, s, parts) == ("miss", "none")
    assert dash.page_change({"v": dash.PAGE_V, "sig": "x", "layout": LAYOUT, "parts": parts}, s, parts) == ("stale", "unknown")


# ---- quick (stale-while-revalidate) and the per-workspace single flight


def test_quick_stale_returns_the_cached_layout_without_the_model(gl_home):
    _page(_puck())
    designed = json.loads(_cache_file().read_text())["designed"]
    out, calls, ev = _page(_puck(state="working"), quick=True)
    assert calls == 0 and out["stale"] is True and out["layout"] == LAYOUT and out["designed"] == designed
    assert out["facts"] == {"puck": _puck(state="working")} and "parts" not in out
    assert (ev["op"], ev["changed"], ev["result"]) == ("stale", "state", "deferred") and "design_secs" not in ev
    assert json.loads(_cache_file().read_text())["sig"] == dash.sig(_puck())  # the cache waits for the real designer
    out, calls, _ = _page(_puck(state="working"))  # the follow-up without quick designs it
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
        dash._write_json(_cache_file(), {"v": dash.PAGE_V, "sig": dash.sig(_puck()), "parts": dash.sig_parts(_puck()),
                                         "designed": 7, "layout": LAYOUT})
        yield True
    monkeypatch.setattr(dash, "_page_lock", other_run_finished)
    out, calls, ev = _page(_puck())
    assert calls == 0 and out["designed"] == 7 and (ev["op"], ev["result"]) == ("miss", "shared") and "design_secs" not in ev
    _, calls, ev = _page(_puck(), fresh=True)  # the Refresh button asks for a new pick even so
    assert calls == 1 and "result" not in ev


def test_a_held_lock_keeps_the_cached_layout_after_the_wait(gl_home, monkeypatch):
    _page(_puck())
    monkeypatch.setattr(dash, "PAGE_LOCK_WAIT", 0)
    with dash._page_lock("ws") as held:  # another run is designing this workspace
        assert held is True
        out, calls, ev = _page(_puck(state="working"))
    assert calls == 0 and out["layout"] == LAYOUT and "stale" not in out and "error" not in out
    assert (ev["op"], ev["result"]) == ("stale", "busy") and isinstance(ev["lock_secs"], int | float)
    _, calls, _ = _page(_puck(state="working"))  # released: the next run designs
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
