"""Wire invariants across full frames, repeated thumbnails, and a bounded receiver."""
from collections import OrderedDict
from contextlib import contextmanager
import copy
import re
from pathlib import Path

import dash


def _row(i):
    return {"name": f"workspace-{i}", "mr": {"verify": {"thumbs_hash": f"hash-{i}", "thumbs": [{"data_uri": f"data-{i}"}]}}}


def test_overflow_cannot_send_a_reference_evicted_by_swift():
    limit = 200
    count = limit + 5
    rows = [_row(i) for i in range(count)]
    state, cache = dash._stream_state(), OrderedDict()
    for i, items in enumerate([rows, rows, list(reversed(rows)), rows[:8], rows[1:7]]):
        frame = dash._encode_delta_frame({"ts": i, "scanned": i, "pucks": items}, state)
        assert frame["kind"] == ("full" if i == 0 else "delta")
        assert len(frame["pucks"]) == len(items)
        for row, expected in zip(frame["pucks"], items, strict=True):
            verify = row["mr"]["verify"]
            key = verify["thumbs_hash"]
            if "thumbs" in verify:
                cache[key] = verify["thumbs"]
            assert key in cache, f"receiver would have to resync on frame {i}, {key}"
            cache.move_to_end(key)
            if len(cache) > limit:
                cache.popitem(last=False)
            assert cache[key] == expected["mr"]["verify"]["thumbs"]
        assert items == [_row(int(row["name"].split("-")[-1])) for row in items]
    assert all("thumbs" not in row["mr"]["verify"] for row in frame["pucks"])


def test_pane_events_survive_a_board_change_with_an_unchanged_sidebar():
    state = dash._stream_state()
    sidebar = {"listedAt": 1, "worktrees": [{"name": "one"}]}
    board = {"ts": 1, "pucks": [_row(1)], "basement": sidebar}
    full = dash._encode_delta_frame(board, state, with_trees=True)
    events = [{"event": "stop", "pane": "%1"}]
    changed = {"ts": 2, "pucks": [_row(2)], "basement": {**sidebar, "listedAt": 2, "pane_events": events}}
    delta = dash._encode_delta_frame(changed, state, with_trees=True)
    assert delta["kind"] == "delta" and delta["base_seq"] == full["seq"]
    assert delta["basement_rev"] == full["basement_rev"] and "basement" not in delta
    assert delta["listedAt"] == 2 and delta["pane_events"] == events
    following = dash._encode_delta_frame({**changed, "ts": 3, "basement": {**sidebar, "listedAt": 3}}, state, with_trees=True)
    assert following["kind"] == "heartbeat" and following["pane_events"] == []


def test_receiver_and_sender_agree_on_thumbnail_capacity():
    import dashboard_stream
    swift = Path(__file__).resolve().parents[1] / "app" / "Sources" / "HostRouting.swift"
    limit = re.search(r"static let thumbsCacheLimit = (\d+)", swift.read_text())
    assert limit and int(limit[1]) == dashboard_stream.THUMBS_CACHE_LIMIT


def test_digest_avoids_reserializing_cached_data_but_tracks_metadata_and_missing_hash(monkeypatch):
    import dashboard_stream
    row = _row(1)
    frame = {"ts": 1, "pucks": [row]}
    original = copy.deepcopy(frame)
    actual = dashboard_stream.json.dumps
    sizes = []

    def count(*args, **kw):
        out = actual(*args, **kw)
        sizes.append(len(out))
        return out

    monkeypatch.setattr(dashboard_stream.json, "dumps", count)
    digest = dash._frame_digest(frame)
    assert frame == original
    verify = row["mr"]["verify"]
    verify["thumbs"][0]["data_uri"] = "x" * 100_000
    verify["thumbs_hash"] = "changed"
    changed = dash._frame_digest(frame)
    assert digest != changed and max(sizes) < 1000
    verify["verdict"] = "fail"
    assert changed != dash._frame_digest(frame)
    del verify["thumbs_hash"]
    unkeyed = dash._frame_digest(frame)
    verify["thumbs"][0]["data_uri"] = "y" * 100_000
    assert unkeyed != dash._frame_digest(frame)


def test_only_validated_local_images_can_supply_a_wire_identity(gl_home, tmp_path):
    root = gl_home / "verify"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"private")
    alias = root / "shortcut.png"
    alias.symlink_to(outside)
    draft = {"verdict": "pass", "screenshots": [str(outside), str(alias), "\0", None],
             "thumbs": [{"data_uri": "unverified"}], "thumbs_hash": "stale"}
    src = {"mr": {"verify": draft}}
    expected = copy.deepcopy(src)
    verify = dash._puck_mr(src, dash.DisplayFrame())["verify"]
    assert verify == {"verdict": "pass", "screenshots": draft["screenshots"]}
    assert src == expected
    alias.unlink()
    alias.write_bytes(b"verified")
    updated = dash._puck_mr(src, dash.DisplayFrame())["verify"]
    assert updated["thumbs_hash"] != "stale"
    assert updated["thumbs"] == [{"label": "shortcut", "data_uri": "data:image/png;base64,dmVyaWZpZWQ="}]


def test_accepted_files_are_shared_per_frame_and_cache_is_bounded(gl_home, monkeypatch):
    from unittest.mock import patch

    import dashboard_thumbs as dt

    root = gl_home / "verify"
    root.mkdir()
    png, jpg, other = [root / name for name in ("one.png", "one.jpg", "two.png")]
    for path in (png, jpg, other):
        path.write_bytes(b"same")
    monkeypatch.setattr(dt, "_CACHE_LIMIT", 2)
    dt.clear_cache()
    with patch.object(dt, "_encode", wraps=dt._encode) as encode, \
            patch.object(dt.base64, "b64encode", wraps=dt.base64.b64encode) as convert:
        def read(reader, *paths):
            return reader.read("", {"screenshots": [str(p) for p in paths]})

        reader = dt.Thumbnails(root)
        items, png_hash = read(reader, png, png)
        assert len(items) == 1
        items[0]["label"] = "modified"
        assert read(reader, png)[0][0]["label"] == "one"
        assert encode.call_count == 1
        assert read(dt.Thumbnails(root), png)[1] == png_hash
        assert encode.call_count == 2 and convert.call_count == 1
        _, jpg_hash = read(reader, jpg)
        assert png_hash != jpg_hash
        assert read(dt.Thumbnails(root), png)[1] == png_hash  # touch png before the eviction
        _, other_hash = read(reader, other)
        assert other_hash not in (jpg_hash, png_hash)
        assert list(dt._CACHE) == [png, other]
        assert convert.call_count == 3
        assert read(reader, png, jpg)[1] != read(reader, jpg, png)[1]
        assert reader.read("", {"screenshots": [str(png)]}, limit=0) == ([], "")


def test_thumbnail_skips_files_replaced_or_grown_during_read_and_retries_next_frame(gl_home, monkeypatch):
    import dashboard_thumbs as dt

    root = gl_home / "verify"
    root.mkdir()
    replaced, grown, stable, unused = files = [root / f"{i}.png" for i in range(4)]
    for path in files:
        path.write_bytes(b"before")
    record = {"screenshots": [str(p) for p in files]}
    reads = []

    @contextmanager
    def changed_on_open(path, *args, **kwargs):
        reads.append(path)
        if path == replaced:
            other = root / "new"
            other.write_bytes(b"new")
            other.replace(path)
        elif path == grown:
            path.write_bytes(b"x" * (dt._MAX_BYTES + 1))
        with open(path, *args, **kwargs) as handle:
            yield handle

    with monkeypatch.context() as m:
        m.setattr(dt, "open", changed_on_open, raising=False)
        images, key = dt.Thumbnails(root).read("", record, limit=1)
    assert reads == [replaced, grown, stable]
    assert [entry["label"] for entry in images] == [stable.stem] and key
    assert replaced not in dt._CACHE and grown not in dt._CACHE
    images, new_key = dt.Thumbnails(root).read("", record)
    assert [entry["label"] for entry in images] == [replaced.stem, stable.stem, unused.stem]
    assert key != new_key


def test_evidence_refresh_handles_size_limits_overwrites_and_platforms(gl_home, tmp_path):
    import os

    import dashboard_thumbs as dt
    from _gl import apple_common

    root = gl_home / "verify"
    root.mkdir()
    reader = dt.Thumbnails(root)
    ws = tmp_path / "workspace"
    assert reader.read(ws) == ([], "")
    folder = root / "web" / apple_common.workspace_slug(ws)
    folder.mkdir(parents=True)
    png = folder / "evidence.png"
    png.write_bytes(b"a" * 512 * 1024)
    stamp = png.stat()
    images, key = dt.Thumbnails(root).read(ws)
    assert len(images) == 1
    os.utime(png, (stamp.st_atime, stamp.st_mtime - 10))
    assert dt.Thumbnails(root).read(ws)[1] == key  # a touch alone is not a new image
    png.write_bytes(b"a" * (512 * 1024 - 1) + b"b")
    os.utime(png, (stamp.st_atime, stamp.st_mtime - 10))
    assert dt.Thumbnails(root).read(ws)[1] != key
    png.write_bytes(b"a" * (512 * 1024 + 1))
    assert dt.Thumbnails(root).read(ws) == ([], "")


def test_board_snapshot_omits_thumbs_while_detail_and_page_facts_keep_them(gl_home, monkeypatch):
    import json
    from unittest.mock import patch

    import dashboard_thumbs as dt

    root = gl_home / "verify"
    root.mkdir()
    shot = root / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nverified")
    ws = gl_home / "ws-0"
    ws.mkdir()
    row = {
        "id": "ws-0", "name": "ws-0", "path": str(ws), "project": "acme/app", "forge": "github", "goal": "Verify UI",
        "mr": {
            "iid": 1, "ref": "#1", "forge": "github", "state": "opened", "role": "author", "sha": "abc123",
            "verify": {
                "verdict": "pass", "screenshots": [str(shot)],
                "thumbs": [{"label": "stale", "data_uri": "data:image/png;base64,AAAA"}], "thumbs_hash": "stale",
            },
        },
        "next": {"step": "ready", "owner": "greenlight", "action": "mark ready for review"},
        "agent": {"state": "none", "type": None, "last": ""},
    }
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    live = {"ws-0": ({"displayName": "ws-0", "worktreeId": "ws-0", "path": str(ws), "comment": "Verify UI",
                      "branch": "refs/heads/ws-0", "repo": "app", "agents": []}, {})}
    monkeypatch.setattr(dash, "live_agents", lambda **kw: live)
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    monkeypatch.setattr(dash, "usage_now", lambda since=0: [])
    monkeypatch.setattr(dash, "add_sessions", lambda *args, **kwargs: None)
    dt.clear_cache()

    with patch.object(dt, "_encode", wraps=dt._encode) as encode:
        board = dash.snapshot(live=live)
        verify = board["pucks"][0]["mr"]["verify"]
        assert verify["verdict"] == "pass"
        assert verify["screenshots"] == [str(shot)]
        assert "thumbs" not in verify and "thumbs_hash" not in verify
        assert encode.call_count == 0

        detail = dash.snapshot(full=True, live=live, only_name="ws-0")
        d_verify = detail["pucks"][0]["mr"]["verify"]
        assert d_verify["thumbs"][0]["label"] == "shot"
        assert d_verify["thumbs"][0]["data_uri"].startswith("data:image/png;base64,")
        assert d_verify["thumbs_hash"] and d_verify["thumbs_hash"] != "stale"
        assert encode.call_count == 1

    monkeypatch.setattr(dash, "history", lambda name: [])
    monkeypatch.setattr(dash, "git_facts", lambda path: {"commits": []})
    monkeypatch.setattr(dash, "mr_facts", lambda *args: {"pipeline": "success"})
    monkeypatch.setattr(dash.greenlight, "verify_status", lambda *args: {"verdict": "pass", "screenshots": [str(shot)]})
    page_facts = dash.facts("ws-0")
    assert page_facts["verify"]["thumbs"][0]["label"] == "shot"
    assert page_facts["verify"]["thumbs"][0]["data_uri"].startswith("data:image/png;base64,")
