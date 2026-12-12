"""Dashboard stream encoding. One independent sequence, revision and thumbnail cache per connection."""

from collections import OrderedDict
import hashlib
import json
import os
import time


# Each omitted image must already be in the native receiver's LRU at this point in the row order.
THUMBS_CACHE_LIMIT = 200  # DashStreamState.thumbsCacheLimit in HostRouting.swift
_BOARD_META = frozenset({"ts", "usage", "hostMetrics", "basement", "basement_error", "rev", "seq", "kind", "basement_rev", "base_seq"})
_SIDEBAR_META = frozenset({"ts", "listedAt", "usage", "hostMetrics", "pane_events"})


def _thumbnail_key(puck: dict) -> str | None:
    mr = puck.get("mr")
    verify = mr.get("verify") if isinstance(mr, dict) else None
    if not isinstance(verify, dict) or "thumbs" not in verify:
        return None
    key = verify.get("thumbs_hash")
    return key if isinstance(key, str) and key else None


def _without_thumbnails(puck: dict) -> dict:
    mr = puck["mr"]
    verify = {k: v for k, v in mr["verify"].items() if k != "thumbs"}
    return {**puck, "mr": {**mr, "verify": verify}}


def _wire_pucks(pucks: list[dict], sent: OrderedDict[str, None], *, full: bool = False) -> list[dict]:
    """Simulate the receiver in wire order, including evictions within a single large update."""
    if full:
        sent.clear()
    out = []
    for puck in pucks:
        key = _thumbnail_key(puck)
        if key is not None:
            if key in sent:
                sent.move_to_end(key)
                if not full:
                    puck = _without_thumbnails(puck)
            else:
                sent[key] = None
                if len(sent) > THUMBS_CACHE_LIMIT:
                    sent.popitem(last=False)
        out.append(puck)
    return out


def _digest(core: dict) -> str:
    return hashlib.sha1(json.dumps(core, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def frame_digest(s: dict) -> str:
    """A revision covers the displayed board. thumbs_hash already includes each label, type and file's bytes."""
    core = {k: v for k, v in s.items() if k not in _BOARD_META}
    if core.get("pucks"):
        core["pucks"] = [_without_thumbnails(p) if _thumbnail_key(p) else p for p in core["pucks"]]
    return _digest(core)


def basement_digest(b) -> str:
    if not isinstance(b, dict):
        return ""
    return _digest({k: v for k, v in b.items() if k not in _SIDEBAR_META})


def stream_state() -> dict:
    """One `dash.py stream`'s framing state. boot: a restarted stream's revs never repeat the last one's, so the page keeps its
    skip-render signature (rev) across restarts."""
    return {
        "seq": 0, "rev": 0, "basement_rev": 0, "last_digest": "", "last_basement_digest": "",
        "sent_full": False, "sent_thumbs": OrderedDict(), "sent_keys": set(), "had_host_metrics": False,
        "boot": f"{os.getpid():x}.{time.time_ns():x}",
    }


def next_rev(s: dict, st: dict) -> tuple[str, bool]:
    """The frame's rev, "<boot>:<n>" with n bumped when the board changed, and whether it did."""
    digest = frame_digest(s)
    changed = digest != st["last_digest"]
    if changed:
        st["rev"] += 1
        st["last_digest"] = digest
    return f"{st['boot']}:{st['rev']}", changed


def encode_delta_frame(s: dict, st: dict, *, with_trees: bool = False) -> dict:
    """Apply GREENLIGHT_STREAM_DELTA=1 heartbeat/delta framing with seq/rev/thumbs_hash tracking."""
    rev, center_changed = next_rev(s, st)
    b_digest = basement_digest(s.get("basement")) if "basement" in s else ""
    basement_changed = ("basement" in s) and (b_digest != st["last_basement_digest"])
    if basement_changed:
        st["basement_rev"] += 1
        st["last_basement_digest"] = b_digest
    st["seq"] += 1
    meta = {"seq": st["seq"], "rev": rev, "basement_rev": st["basement_rev"]}
    b_err = {"basement_error": True} if (with_trees and "basement" not in s) else {}
    cur_center_keys = s.keys() - _BOARD_META - {"pane_events"}
    if not st["sent_full"]:
        st["sent_full"] = True
        st["sent_keys"] = cur_center_keys
        st["had_host_metrics"] = "hostMetrics" in s
        _wire_pucks(s.get("pucks") or [], st["sent_thumbs"], full=True)
        return {"kind": "full", **meta, **s}
    pane_evs = (s.get("basement") or {}).get("pane_events") or []
    hm_field = {"hostMetrics": s["hostMetrics"]} if "hostMetrics" in s else ({"hostMetrics": None} if st.get("had_host_metrics") else {})
    st["had_host_metrics"] = "hostMetrics" in s
    # listedAt: when this frame listed the worktrees it says are unchanged, so the app can put that listing back over a one-off
    # fetch's older answer (or a failed fetch's listOk false), and never over a newer one
    listed = {"listedAt": s["basement"]["listedAt"]} if not basement_changed and "listedAt" in (s.get("basement") or {}) else {}
    if not center_changed and not basement_changed:
        return {"kind": "heartbeat", **meta, "ts": s["ts"], "usage": s.get("usage", []), **hm_field, **b_err, **listed, "pane_events": pane_evs}
    out: dict = {"kind": "delta", "base_seq": st["seq"] - 1, **meta, "ts": s["ts"], "usage": s.get("usage", []), **hm_field, **b_err, **listed}
    if center_changed:
        for k in st.get("sent_keys", set()) - cur_center_keys:
            out[k] = None
        for k in cur_center_keys:
            out[k] = _wire_pucks(s[k], st["sent_thumbs"]) if k == "pucks" else s[k]
        st["sent_keys"] = cur_center_keys
    if basement_changed:
        out["basement"] = s["basement"]
    elif pane_evs:
        out["pane_events"] = pane_evs
    return out
