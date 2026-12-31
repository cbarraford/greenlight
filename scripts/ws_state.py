#!/usr/bin/env python3
"""Workspace state cards: a small structured handoff per workspace, so a new or failed-over agent (and the chat) starts
from what is known instead of re-reading the board, the history and the transcript.

    ws_state.py show <ws> [--json]          the card
    ws_state.py brief <ws>                  the block a dispatch prompt carries (what orchestrate.py injects)
    ws_state.py set <ws> [--hypothesis T] [--decision T]... [--failed T]... [--risk T]... [--clear-risks]
                                            an agent (or you) records what it learned; lists append, newest first
    ws_state.py top <query> [-k K] [--json] the K cards and memory notes most relevant to the query
    ws_state.py observe                     refresh every card from ~/.greenlight/last.json (orchestrate.py tick does this)
    ws_state.py reindex                     rebuild the search index from the cards and memory notes

A card is ~/.greenlight/state/<ws>.json (filename special characters are percent-encoded):
    goal_contract       the goal, and what "done" means for it (the MR merging through its lifecycle, or the free-form goal)
    current_hypothesis  what the agent thinks is going on: its own note (`set --hypothesis`) while the stage holds, else its
                        last message
    decisions_made      the user's answers about this workspace (decisions.jsonl), handoffs, greenlight's judged forks
    failed_approaches   dispatches that ended with the step unchanged, and what agents recorded with `set --failed`
    touched_files       the branch's changed files against its target, plus uncommitted ones
    open_risks          what's wrong now (failed jobs, conflicts, open threads, a hold, a logged-out agent) and noted risks
    last_stage          lifecycle sub-stage and step/owner, e.g. "4.3 threads/agent"
    overlaps            active sibling workspaces of the repo that change the same files (conflict_radar.py): each with
                        its severity (hunk_conflict / file_overlap) and the files and line ranges
It's updated at every transition (orchestrate.py tick → observe) and whenever an agent runs `set`.

Retrieval (`top`, chat.py's context): an inverted index in ~/.greenlight/state/index.sqlite, table
postings(term, doc, tf) with PRIMARY KEY (term, doc) WITHOUT ROWID, i.e. a B-tree keyed by term. A query of |q| terms
reads only those terms' posting lists: each lookup is O(log P) (P = postings in the index, ~ N·terms per card) plus the
length p_t of the term's list, then BM25 over the C candidates and a heap for the top K: O(|q|·log P + Σp_t + C·log K).
That is O(log N) per term for specific words (a workspace name, a file, an MR number, an error) whose lists are short;
a term that's in more than half the cards is dropped when the query has better ones, but a query of only common words
still reads lists as long as N, so the worst case is O(|q|·N), not O(log N). Writing a card re-indexes that card only:
O(its terms · log P). Nothing loads every card per query; the old BOARD sent every workspace's line (O(N) tokens).
Memory notes are indexed too; a query stats each note file to pick up edits (O(M), M = notes, a few dozen).
The doc count and total length BM25 needs are kept counters (table stats), not aggregates over every doc.

Stdlib only; never imports greenlight.py (its import reads config and may call the forge).
"""
import contextlib
import copy
import fcntl
from functools import cached_property
import hashlib
import heapq
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from urllib.parse import quote
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ade_common  # noqa: E402
import diag  # noqa: E402
import fullsend  # noqa: E402
import phone_origin  # noqa: E402
from update import stable_script  # noqa: E402

from _gl import paths as _paths
from _gl import state_io


def _state() -> Path:
    return globals().get("STATE") or _paths.home()


def _dir() -> Path:
    return globals().get("DIR") or (_state() / "state")


def __getattr__(name: str):
    if name == "STATE":
        return _paths.home()
    if name == "DIR":
        return _paths.state_path("state")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
ROOT = Path(__file__).resolve().parent.parent  # the skill dir
MEMORY = Path(os.environ.get("GREENLIGHT_MEMORY") or ROOT / "memory")  # the owner's notes (SKILL.md)
CAPS = {"decisions_made": 15, "noted_decisions": 15, "failed_approaches": 10, "touched_files": 40, "open_risks": 12, "noted_risks": 8,
        "touched_committed": 40, "touched_dirty": 40, "transitions": 20, "dispatches": 12, "activity": 500}
FIELDS = ("goal_contract", "current_hypothesis", "decisions_made", "failed_approaches", "touched_files", "open_risks", "last_stage")
BRIEF_CAP = 3000  # chars of card in a dispatch prompt
STOP = set("the a an and or of to in on for is are was be it its this that with by at as from not no do does did what which "
           "who how why when where me my you your we our i next now status please thanks up get going should can could would "
           "will any all there here about just".split())  # chat filler: "what next?" names no workspace
FLOOR = 0.3  # a hit scoring under this share of the best one isn't relevant, only nearby
TOKEN_RE = re.compile(r"[a-z0-9_]{2,}")


_CACHE_LOCK = threading.Lock()
_CARD_CACHE: dict[str, tuple[tuple[int, ...], str, str | None]] = {}
_OWNER_CACHE: dict[str, tuple[tuple[int, ...], dict]] = {}
_CACHE_MAX = 512
_UNSET = object()


def clear_caches():
    """Clear in-process stat caches (used by tests and explicit resets)."""
    with _CACHE_LOCK:
        _CARD_CACHE.clear()
        _OWNER_CACHE.clear()


def _stat_key(p: Path) -> tuple[int, ...] | None:
    try:
        return diag.stat_key(p, p.stat())
    except OSError:
        return None


def _read_cached_card_entry(p: Path) -> tuple[str, str | None] | None:
    """Return (raw_json_text, card_id) cached by (path, ino, mtime_ns, size). Avoids slow copy.deepcopy."""
    skey = _stat_key(p)
    if skey is None:
        return None
    pk = str(p)
    with _CACHE_LOCK:
        hit = _CARD_CACHE.get(pk)
        if hit and hit[0] == skey:
            return hit[1], hit[2]
    try:
        text = p.read_text()
        raw = json.loads(text)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    cid = raw.get("id")
    cid_str = cid if isinstance(cid, str) else None
    with _CACHE_LOCK:
        if len(_CARD_CACHE) >= _CACHE_MAX:
            _CARD_CACHE.clear()
        _CARD_CACHE[pk] = (skey, text, cid_str)
    return text, cid_str


def _card_id(name: str) -> tuple[bool, str | None]:
    """Return (exists_and_valid, card_id) without parsing/cloning the full card on cache hit."""
    ent = _read_cached_card_entry(path(name))
    return (True, ent[1]) if ent is not None else (False, None)


def _read_cached_json(p: Path, cache: dict[str, tuple[tuple[int, ...], dict]]) -> dict | None:
    skey = _stat_key(p)
    if skey is None:
        return None
    pk = str(p)
    with _CACHE_LOCK:
        hit = cache.get(pk)
        if hit and hit[0] == skey:
            return hit[1]
    try:
        raw = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    with _CACHE_LOCK:
        if len(cache) >= _CACHE_MAX:
            cache.clear()
        cache[pk] = (skey, raw)
    return raw


def safe(name):
    """A name as a file's name. One too long for the disk (its limit is 255 bytes, and a Chinese character is 9 here)
    is cut and told apart by a digest: 236 leaves room for `.json` and atomic_write_text's temp suffix."""
    s = quote(name, safe="")
    return s if len(s) <= 236 else f"{s[:200]}~{digest(name)}"


def _card_filename(name):
    return f"{safe(name)}.json"


def _owner_filename(worktree_id):
    return f".owner-{digest(worktree_id)}"


def path(name):
    return _dir() / _card_filename(name)


def owner_file(worktree_id):
    return _dir() / _owner_filename(worktree_id)


def _owner(wid):
    record = _read_cached_json(owner_file(wid), _OWNER_CACHE)
    return record["card"] if record and record.get("id") == wid and "card" in record else None


def _legacy_owners():
    for card_file in _dir().glob("*.json"):
        ent = _read_cached_card_entry(card_file)
        if ent and ent[1]:
            card = json.loads(ent[0])
            if card.get("ws"):
                yield ent[1], card["ws"]


def _migrate_owners():
    with index_write_lock():
        if (_dir() / ".owners-migrated").exists():
            return
        for wid, name in _legacy_owners():
            with contextlib.suppress(OSError):
                dest = owner_file(wid)
                tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps({"id": wid, "card": name}))
                os.replace(tmp, dest)
        (_dir() / ".owners-migrated").touch()


def owner_keys(ids, migrate=True):
    """Resolve IDs in O(N), migrating legacy cards once across all future scans."""
    ids = set(ids)
    owners = {wid: name for wid in ids if (name := _owner(wid)) is not None}
    missing = ids - owners.keys()
    if missing and not (_dir() / ".owners-migrated").exists():
        if not migrate:
            owners.update((wid, name) for wid, name in _legacy_owners() if wid in missing)
        else:
            _migrate_owners()
    # A concurrent writer may have created a pointer while we checked the legacy cards.
    for wid in missing - owners.keys():
        if (name := _owner(wid)) is not None:
            owners[wid] = name
    return owners


def _state_filenames(count: int) -> set[str] | None:
    """Skip missing files in bulk reads. Fall back to direct lookups for a large archive.

    All card and pointer filenames are ASCII (URL-escaped or hashed). Folding
    case means a differently cased spelling still gets a real filesystem check
    on both case-sensitive and case-insensitive volumes.
    """
    if count < 32:
        return None
    try:
        names = set()
        with os.scandir(_dir()) as entries:
            for index, entry in enumerate(entries):
                if index >= 4 * count:
                    return None
                names.add(entry.name.lower())
        return names
    except FileNotFoundError:
        return set()
    except OSError:
        return None


class CardSnapshot:
    """One read-only view of owner pointers and card bytes for a display refresh.

    Key assignment depends on the entire set of rows, which can differ between views.
    Share only the file inputs, including misses. Never use this for a write or dispatch.
    """

    def __init__(self):
        self._entries: dict[str, tuple[str, str | None] | None] = {}
        self._owners: dict[str, str | None] = {}
        self._files: set[str] | None = None

    @cached_property
    def _legacy(self):
        if (self._files is not None and not self._files) or (_dir() / ".owners-migrated").exists():
            return {}
        return dict(_legacy_owners())

    def _entry(self, name):
        if name not in self._entries:
            present = self._files is None or (bool(self._files) and _card_filename(name).lower() in self._files)
            self._entries[name] = _read_cached_card_entry(path(name)) if present else None
        return self._entries[name]

    def _id(self, name):
        ent = self._entry(name)
        return (True, ent[1]) if ent is not None else (False, None)

    def keyed(self, rows):
        if not self._entries and not self._owners and any(not r.get("card") for r in rows):
            self._files = _state_filenames(len(rows))
        for row in rows:
            wid = row["id"]
            if not row.get("card") and wid not in self._owners:
                present = self._files is None or (bool(self._files) and _owner_filename(wid) in self._files)
                owner = _owner(wid) if present else None
                self._owners[wid] = owner or self._legacy.get(wid)
        return _assign_keys(rows, self._owners, self._id)

    def load(self, name):
        # Reparse the bytes so views cannot mutate each other's nested card data.
        return _decode_card(name, self._entry(name))


def keyed(rows, migrate=True):
    """Assign durable card keys. A reused display name must not inherit a different worktree's state."""
    owners = owner_keys({r["id"] for r in rows if not r.get("card")}, migrate=migrate)
    return _assign_keys(rows, owners, _card_id)


def _assign_keys(rows, owners, card_id):
    claimed_bare = set()
    assigned = set()
    literal_names = {r["name"] for r in rows}
    for r in rows:
        requested = r.get("card")
        if not requested:
            requested = owners.get(r["id"])
        if requested and requested not in assigned:
            req_exists, req_id = card_id(requested)
            if not req_exists or req_id in (None, r["id"]):
                r["card"] = requested
                assigned.add(requested)
                continue
        name = r["name"]
        base = f"{name}@id-{digest(r['id'])}"
        qualified, suffix = base, 2
        while True:
            q_exists, q_id = card_id(qualified)
            if not (qualified in assigned or qualified in literal_names and qualified != name or q_exists and q_id not in (None, r["id"])):
                break
            qualified, suffix = f"{base}~{suffix}", suffix + 1
        bare_exists, bare_id = card_id(name)
        owned_bare = bare_exists and bare_id == r["id"]
        free_bare = not bare_exists or bare_id is None
        if q_exists:
            r["card"] = qualified
        elif name not in assigned and (owned_bare or free_bare and name not in claimed_bare):
            r["card"] = name
            claimed_bare.add(name)
        else:
            r["card"] = qualified
        assigned.add(r["card"])
    return rows


def blank(name):
    return {"ws": name, **{k: [] if k in CAPS else "" for k in FIELDS}, "goal_source": "", "situation_source": "", "mr_ref": "",
            "noted_risks": [], "noted_decisions": [], "transitions": [], "dispatches": [], "forks": {}, "updated": 0,
            "steward": False, "steward_head": "", "steward_target": "", "steward_reviewed_sha": "",
            "steward_pending_rereview_sha": "", "steward_expecting_from_sha": "", "steward_last_agent_state": "",
            "steward_drift": None, "steward_confirmed_prev": {}, "activity": [], "ci_intel": [], "ci_retries": {}, "overlaps": []}


def load(name):
    return _decode_card(name, _read_cached_card_entry(path(name)))


def _decode_card(name, ent):
    if ent is None:
        return blank(name)
    empty = blank(name)
    card = empty | json.loads(ent[0])
    return card | {k: v for k, v in empty.items() if card[k] is None or isinstance(v, list | dict) and not isinstance(card[k], type(v))}
    # ^ a null list in a hand-edited card, or a word where a list goes, reads as empty


@contextlib.contextmanager
def lock():
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)  # the tick and an agent's `set` can land together
        yield


@contextlib.contextmanager
def index_write_lock():
    """Serialize JSON/index writes with a rebuild, including its dirty-marker cleanup."""
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / ".index-write.lock", "w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        yield


PUBLISH_KEEP = 6  # publish turns the Full send attempt limit counts, kept past the cap so other launches can't evict them
PUBLICATION = ("publish@", "repair-push@")


def _cap_dispatches(ds, n):
    """The newest n dispatches, plus the newest PUBLISH_KEEP publish turns among the rest (in order)."""
    ds = list(ds)
    keep = {id(d) for d in ds[:n]} | {id(d) for d in [d for d in ds if str(d.get("sig") or "").startswith(PUBLICATION)][:PUBLISH_KEEP]}
    return [d for d in ds if id(d) in keep]


def save(card):
    card["updated"] = int(time.time())
    for k, n in CAPS.items():
        card[k] = list(card.get(k) or [])[:n] if k != "dispatches" else _cap_dispatches(card.get(k) or [], n)
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    with index_write_lock():
        index_missing = not (d / "index.sqlite").exists()
        marker = d / ".index-dirty"
        prior_dirty = marker.exists()
        token = uuid.uuid4().hex
        marker.write_text(token)  # a kill after replacing JSON must leave a repair signal
        if card.get("id"):
            owner = owner_file(card["id"])
            record = json.dumps({"id": card["id"], "card": card["ws"]})
            if not owner.exists() or owner.read_text() != record:
                owner_tmp = owner.with_suffix(".tmp")
                owner_tmp.write_text(record)
                os.replace(owner_tmp, owner)
        tmp = path(card["ws"]).with_suffix(".tmp")
        tmp.write_text(json.dumps(card, indent=1))
        if _read_cached_card_entry(path(card["ws"])) is None:
            state_io.set_aside(path(card["ws"]))  # a torn card loaded as blank: keep the notes it still holds
        os.replace(tmp, path(card["ws"]))
        try:
            with index() as db:
                put(db, "card:" + card["ws"], "card", text_of(card))
        except sqlite3.Error:
            return  # the write-ahead marker asks the next query to rebuild
        if not prior_dirty and not index_missing and marker.read_text() == token:
            marker.unlink()  # a clean existing index received this write


def push(lst, item):
    """Newest first, no repeats."""
    item = " ".join(str(item).split())
    return [item] + [x for x in lst if x != item] if item else lst


def update(name, **kw):
    """set's API: hypothesis (str), decision/failed/risk (str or list), clear_risks. Returns the card."""
    with lock():
        c = load(name)
        if kw.get("if_situation") and situation_token(c) != kw["if_situation"]:
            raise SystemExit("workspace situation changed; refresh the state card before writing notes")
        if kw.get("hypothesis"):
            c.update(current_hypothesis=" ".join(kw["hypothesis"].split())[:600], hypothesis_by="note", hypothesis_stage=c["last_stage"])
        if kw.get("clear_risks"):
            c["noted_risks"] = []
        for key, field in (("decision", "decisions_made"), ("failed", "failed_approaches"), ("risk", "noted_risks")):
            vals = kw.get(key) or []
            for v in [vals] if isinstance(vals, str) else vals:
                c[field] = push(c[field], v)
                if key == "decision":
                    c["noted_decisions"] = push(c.get("noted_decisions", []), v)
        c["open_risks"] = merge(c.get("derived_risks", []), c["noted_risks"])
        save(c)
        return c


CI_RETRY_CAP = 80  # room for two full 40-job scans, including groups seen in earlier waves
CI_RECEIPT_CAP = 300
CI_RERUN_KEEP = 3600  # s a re-run job id stays on the card: a prune limit only, must cover ci_intel.RETRY_SETTLE


def set_ci_intel(name, lines):
    """ci_intel.py's classification of the red pipeline's failed jobs (the card's `ci_intel`), saved only on a change."""
    lines = [" ".join(str(x).split())[:300] for x in lines or []][:10]
    with lock():
        c = load(name)
        if c.get("ci_intel") == lines:
            return c
        c["ci_intel"] = lines
        save(c)
        return c


def ci_retry_costs(card, jobs):
    """Charge parallel shards together. A shard refused locally can still use its group's reservation."""
    receipts = card.get("ci_receipts") or {}
    return {k for jid, k in jobs.items() if (receipts.get(jid) or {}).get("credit") != k}


def ci_budget_available(card, keys, cap):
    """Check at planning, queueing and reservation. An old receipt can outlive its exact count."""
    if not keys:
        return True
    tried = card.get("ci_retries") or {}
    if any(tried.get(k, 0) >= cap for k in keys):
        return False
    missing = keys - tried.keys()
    if any(rec.get("key") in missing and (rec.get("credit") or rec.get("status") not in ("queued", "unsent", "superseded"))
           for rec in (card.get("ci_receipts") or {}).values()):
        return False  # the charge is known, but even a second allowance might already have been spent
    heads = {k.partition(":")[0] for k in keys}
    return len(missing) + sum(k.partition(":")[0] in heads for k in tried) <= CI_RETRY_CAP


def ci_slot(job):
    return hashlib.sha256(json.dumps([job.get("stage") or "", job.get("name")]).encode()).hexdigest()[:16]


def ci_replacements(receipts, jobs, slots):
    """Map new IDs to absent queued IDs. Defer if only part of an indistinguishable set changed."""
    incoming: dict[tuple[str, str], list[str]] = {}
    for jid, key in jobs.items():
        if (receipts.get(jid) or {}).get("key") != key:
            incoming.setdefault((key, slots[jid]), []).append(jid)
    absent: dict[tuple[str, str], list[str]] = {}
    for jid, rec in receipts.items():
        if jid not in jobs and rec.get("status") in ("queued", "unsent"):
            absent.setdefault((rec["key"], rec.get("slot", "")), []).append(jid)

    replaced: dict[str, str] = {}
    spare: dict[str, list[str]] = {}
    for slot, new in incoming.items():
        old = absent.get(slot, [])
        if len(old) > len(new):
            return None
        replaced.update(zip(new, old))
        spare.setdefault(slot[0], []).extend(new[len(old):])
    # Legacy receipts lack a slot. Only unmatched IDs can account for those jobs.
    for key, new in spare.items():
        old = absent.get((key, ""), [])
        if new and len(old) > len(new):
            return None
        replaced.update(zip(new, old))
    return replaced


def _ci_batches(receipts, jobs, replaced, costs):
    """New IDs may join one uncharged batch. Never transfer a spent shard's credit."""
    groups: dict[str, set[str]] = {}
    for jid, key in jobs.items():
        ids = groups.setdefault(key, set())
        rec = receipts.get(replaced.get(jid, jid)) or {}
        if rec.get("key") != key or rec.get("status") not in ("queued", "unsent"):
            continue
        if rec.get("batch") and not (rec.get("credit") and key in costs):
            ids.add(rec["batch"])
    return {k: next(iter(ids)) if len(ids) == 1 else uuid.uuid4().hex for k, ids in groups.items()}


def record_ci_retry(name, keys=(), *, jobs=None, cap=1, slots=None, observed=None):
    """Queue the batch. Only charge each group when its first write starts."""
    with lock():
        c = load(name)
        tried = dict(c.get("ci_retries") or {})
        if jobs:
            keys = ci_retry_costs(c, jobs)
            if not ci_budget_available(c, keys, cap):
                return None
            receipts = c.setdefault("ci_receipts", {})
            if any((rec := receipts.get(jid)) and rec.get("key") == k and rec.get("status") in ("reserved", "unknown", "superseded")
                   for jid, k in jobs.items()):
                return None  # a stale plan may not repeat a write with no confirmed outcome, even with cap=2
            replaced = ci_replacements(receipts, jobs, slots) if slots else {}
            observed = observed or {}
            if replaced is None or any(j not in observed or observed[j] != receipts[j].get("batch") for j in replaced.values()):
                return None
            batches = _ci_batches(receipts, jobs, replaced, keys)
            for old in replaced.values():
                receipts[old]["status"] = "superseded"
                receipts[old].pop("credit", None)
            for jid, k in jobs.items():
                receipts.pop(jid, None)
                receipts[jid] = {"status": "queued", "ts": int(time.time()), "key": k, "batch": batches[k]}
                if slots:
                    receipts[jid]["slot"] = slots[jid]
                if k not in keys:
                    receipts[jid]["credit"] = k  # remaining shard of a previously charged group
            keys = ()
            c["ci_receipts"] = dict(list(receipts.items())[-CI_RECEIPT_CAP:])
        for k in keys:
            tried[k] = tried.pop(k, 0) + 1  # re-inserted last: the newest stay when the cap trims
        c["ci_retries"] = dict(list(tried.items())[-CI_RETRY_CAP:])
        save(c)
        return {k: c["ci_retries"][k] for k in keys}


def ci_reruns(card, within, now=None):
    """{job id: when} the forge accepted a retry of it, for those in the last `within` s (card "ci_rerun")."""
    now = time.time() if now is None else now
    rec = card.get("ci_rerun")
    return {k: t for k, t in rec.items() if isinstance(t, int | float) and now - t < within} if isinstance(rec, dict) else {}


def start_ci_job(name, jid, jobs, charged, cap):
    """Only the job crossing the forge boundary is uncertain if the worker stops here."""
    with lock():
        c = load(name)
        key = jobs[jid]
        receipts = c.get("ci_receipts") or {}
        rec = receipts.get(jid) or {}
        if rec.get("key") != key or rec.get("status") != "queued":
            return False
        if rec.get("credit") != key:
            tried = c["ci_retries"]
            if not ci_budget_available(c, {key}, cap):
                return False
            tried[key] = charged[key] = tried.pop(key, 0) + 1
            if len(tried) > CI_RETRY_CAP:
                del tried[next(k for k in tried if k.partition(":")[0] != key.partition(":")[0])]
            for sibling, other in receipts.items():
                same_batch = rec.get("batch") == other.get("batch") if rec.get("batch") else sibling in jobs
                if same_batch and other.get("key") == key and other.get("status") in ("queued", "unsent"):
                    other["credit"] = key
        rec.pop("credit", None)
        rec.update(status="reserved", ts=int(time.time()))
        save(c)
        return True


def finish_ci_retry(name, jobs, charged, outcomes, jid):
    """Only refund requests known never to have run. Unknown results and crashes retain the reservation."""
    now = int(time.time())
    with lock():
        c = load(name)
        key = jobs[jid]
        receipts = c["ci_receipts"]
        rec = receipts[jid]
        rec.update(status=outcomes[jid], ts=now)
        # Refund before the next reservation. A stopped worker may never see that sibling again.
        group = [receipts.get(j) or {} for j, k in jobs.items() if k == key]
        if rec.get("batch"):
            group.extend(other for j, other in receipts.items() if j not in jobs and other.get("batch") == rec["batch"])
        refund = (key in charged and c["ci_retries"].get(key) == charged[key]
                  and all(r.get("key") == key and r.get("status") in ("queued", "unsent", "superseded") for r in group))
        if refund:
            charged.pop(key)
            c["ci_retries"][key] -= 1
            if not c["ci_retries"][key]:
                del c["ci_retries"][key]
            for sibling in group:
                sibling.pop("credit", None)
        accepted = ci_reruns(c, CI_RERUN_KEEP, now)
        if outcomes[jid] == "accepted":
            accepted[jid] = now
        elif outcomes[jid] == "unsent" and not refund:
            rec["credit"] = key
        c["ci_rerun"] = accepted
        save(c)


def merge(*lists):
    return list(dict.fromkeys(x for lst in lists for x in lst))


ACTIVITY_EXTRA = {"state": str, "secs": int, "agent": str, "model": str, "effort": str, "subscription": str, "prob": float,
                  "role": str, "handoff_from": str, "routed": str,  # role: verify/push/build; handoff_from/routed: token handoff
                  "verdict": str, "score": float,  # a verifier's pass/fail/uncertain and its grade's average, out of 5
                  "checks": str,  # what a step checked: "goal=f,bugs=p" (verify_checks)
                  "busy": str}  # how busy an agent's run was: ten digits, start to end (transcripts.busy_string)
BUILD_KINDS = ("conflicts", "ci", "threads")  # the moves that change the MR's code (not verify, review, or the suggested next step):
# orchestrate.FIX_KIND's values but "verify" (not imported here: orchestrate imports this module)


def started_line(kind, agent, source, subscription="default"):
    """A launch's activity summary, which orchestrate.STARTED_RE reads back for its agent."""
    suffix = f" · {subscription}" if subscription != "default" else ""
    return f"Started {kind} ({agent} via {source}){suffix}"


def append_activity(card, summary, *, kind="event", step="", sha="", target="", detail="", ok=True, ts=None, **extra):
    """Prepend a structured per-MR activity entry to a card dict in place. extra: any of ACTIVITY_EXTRA (unset ones left out):
    secs it took, the agent and model that did it, the effort, prob (how sure Chief was of a call it made for you), and a
    verifier's verdict and score. ts: when it happened, if not now."""
    text = " ".join(str(summary or "").split())[:200]
    if not text:
        return card
    entry = {
        "ts": int(ts or time.time()), "kind": str(kind or "event"), "step": str(step or ""),
        "sha": str(sha or "")[:12], "target": str(target or ""),
        "summary": text, "detail": " ".join(str(detail or "").split())[:300], "ok": bool(ok),
    }
    for k, cast in ACTIVITY_EXTRA.items():
        v = extra.get(k)
        if v is None or v == "":
            continue
        with contextlib.suppress(TypeError, ValueError):
            entry[k] = round(cast(v), 3) if cast is float else max(0, cast(v)) if cast is int else cast(v)[:80]
    card["activity"] = [entry] + list(card.get("activity") or [])[:CAPS["activity"] - 1]
    return card


def record_activity(name, summary, **kw):
    """Atomically record a per-MR activity entry on a workspace card."""
    with lock():
        c = load(name)
        append_activity(c, summary, **kw)
        save(c)
        return c


VERDICT_SAY = {"pass": "Verify passed", "fail": "Verify failed", "uncertain": "Verify uncertain"}


def verify_checks(rec):
    """What a try-out checked, as "goal=f,bugs=p": f checked, p partly, n not, x found a problem. Only what it recorded, never a guess."""
    quality = rec.get("quality") if isinstance(rec.get("quality"), dict) else {}
    said = {k: v["state"][0] for k, v in quality.items() if isinstance(v, dict) and v.get("state") in ("full", "part", "none")}
    scores = rec.get("scores") if isinstance(rec.get("scores"), dict) else {}
    for area, key in (("goal", "goal_fit"), ("reliability", "surface_realism"), ("ux", "ux_craft")):
        entry = scores.get(key)
        n = entry.get("score") if isinstance(entry, dict) else None
        if area not in said and isinstance(n, int | float) and not isinstance(n, bool):
            said[area] = "f" if n >= 4 else "p" if n >= 3 else "n"
    if rec.get("verdict") == "fail":
        said["goal"] = "x"
    return ",".join(f"{k}={v}" for k, v in said.items())


def record_verdict(project, iid, rec):
    """Log a verifier's verdict on every scanned workspace of `project`'s MR `iid`: verify.json keeps only the latest one."""
    sha, score = str(rec.get("sha") or ""), (rec.get("grade") or {}).get("average")
    found = {forge: cards_for_mr(forge, project, iid) for forge in ("github", "gitlab")}
    if all(found.values()):  # a receipt doesn't name its forge: with a namesake on the other one, only the MR at its commit
        found = {forge: [(k, r) for k, r in rows if sha and str((r.get("mr") or {}).get("sha") or "").startswith(sha)] for forge, rows in found.items()}
    summary = VERDICT_SAY[rec["verdict"]] + (f": {score:g} of 5" if isinstance(score, int | float) else "")
    for key, row in (x for rows in found.values() for x in rows):
        record_activity(key, summary, kind="verify", step="verified", sha=sha, target=(row.get("mr") or {}).get("target_branch"),
                        detail=rec.get("summary"), ok=rec["verdict"] != "fail", ts=rec.get("ts"), verdict=rec["verdict"], score=score, checks=verify_checks(rec) or None)


def activity_of(card, limit=30):
    """Return the card's per-MR activity entries (newest first), falling back to stage transitions."""
    items = list(card.get("activity") or [])
    if not items and card.get("transitions"):
        items = [{"ts": t.get("ts", 0), "kind": "stage", "step": "", "sha": "", "target": "",
                  "summary": f"{t.get('from') or '(new)'} → {t.get('to') or ''}", "detail": "", "ok": True}
                 for t in card["transitions"]]
    return items[:limit]


MR_REF_RE = re.compile(r"^(?:(?P<proj>[\w.-]+(?:/[\w.-]+)+))?(?P<sigil>[#!])(?P<iid>\d+)$")


def _named(rows):
    """Copies of the scan rows a card can belong to (a damaged last.json can hold others)."""
    return [dict(r) for r in (rows if isinstance(rows, list) else ()) if isinstance(r, dict)
            and all(isinstance(r.get(k), str) and r[k] for k in ("id", "name")) and isinstance(r.get("card"), str | None)]


def _scan_rows(rows=None):
    if rows is None:
        try:
            rows = json.loads((_state() / "last.json").read_text()).get("rows") or []
        except (OSError, ValueError, AttributeError):
            rows = []
    return keyed(_named(rows), migrate=False) if rows else []


def cards_for_mr(forge, project, iid, rows=None):
    """Return all scanned (card_key, row) pairs matching (forge, project, iid) — supports multi-worktree MRs."""
    if not (forge and project and iid is not None):
        return []
    iid_int = int(iid)
    return [(r["card"], r) for r in _scan_rows(rows)
            if (r.get("mr") or {}).get("iid") == iid_int and r.get("forge") == forge and r.get("project") == project]


def is_stale_confirmed(card, sha="", target=""):
    """True while a scan row still carries the pre-confirmation SHA/target within the 5-minute grace window."""
    prev = card.get("steward_confirmed_prev") or {}
    if not prev or int(time.time()) - int(prev.get("ts") or 0) >= 300:
        return False
    stale_t = bool(target and prev.get("target") == target and target != card.get("steward_target"))
    stale_s = bool(sha and prev.get("sha") == sha and sha != card.get("steward_head"))
    return stale_t or stale_s


def _real_path(p):
    """The folder a path names, or "" when it names none: not a string, unreadable, or relative to a deleted folder."""
    try:
        return os.path.realpath(os.path.expanduser(p)) if p and isinstance(p, str) else ""
    except (OSError, ValueError):
        return ""


def _row_at(arg, rows):
    """The scan row whose worktree is the folder `arg` names, or None."""
    real = _real_path(arg)
    hits = [r for r in rows if real and _real_path(r.get("path")) == real]
    if len(hits) > 1:
        raise ValueError(f"ambiguous workspace {arg!r}: pass the exact card key")
    return hits[0] if hits else None


def _arg_matches_row(arg, row, project=None):
    """Whether `arg` (workspace name, card key, path, or #N/!N MR ref) identifies `row`."""
    if not arg:
        return True
    if arg in (row.get("name"), row.get("card")):
        return True
    arg_real = _real_path(arg)
    if arg_real and arg_real == _real_path(row.get("path")):
        return True
    if m := MR_REF_RE.match(arg.strip()):
        forge = "github" if m.group("sigil") == "#" else "gitlab"
        iid, proj = int(m.group("iid")), (project or m.group("proj") or "").strip()
        return (
            (row.get("mr") or {}).get("iid") == iid
            and row.get("forge") == forge
            and (not proj or row.get("project") == proj or str(row.get("project") or "").endswith("/" + proj))
        )
    return False


def resolve_card_key(arg, project=None, rows=None, *, ws_path=None):
    """Resolve a workspace name, exact card key, worktree path, or #N/!N MR ref against last.json. Returns (card_key, row|None)."""
    rows = _scan_rows(rows)
    if ws_path:
        if row := _row_at(ws_path, rows):
            if not _arg_matches_row(arg, row, project):
                raise LookupError(f"workspace {arg!r} not found at {ws_path!r}")
            return row["card"], row
        raise LookupError(f"no scanned workspace found at {ws_path!r}")
    m = MR_REF_RE.match((arg or "").strip())
    if m:
        if not project and (row := _row_at(arg, rows)):  # a relative path can end in #N too: spaces/fix#12
            return row["card"], row
        forge = "github" if m.group("sigil") == "#" else "gitlab"
        iid, proj = int(m.group("iid")), (project or m.group("proj") or "").strip()
        hits = [r for r in rows if (r.get("mr") or {}).get("iid") == iid and r.get("forge") == forge
                and (not proj or r.get("project") == proj or str(r.get("project") or "").endswith("/" + proj))]
        if not hits:
            raise LookupError(f"no scanned workspace found for {arg}")
        if len(hits) > 1:
            raise ValueError(f"ambiguous MR {arg}: pass --project ({', '.join(sorted(r.get('project') or r['name'] for r in hits))})")
        return hits[0]["card"], hits[0]
    exact = [r for r in rows if r.get("card") == arg]
    if len(exact) == 1:
        return exact[0]["card"], exact[0]
    by_name = [r for r in rows if r.get("name") == arg]
    if len(by_name) > 1:
        raise ValueError(f"ambiguous workspace {arg!r}: pass the exact card key")
    if len(by_name) == 1:
        return by_name[0]["card"], by_name[0]
    if row := _row_at(arg, rows):
        return row["card"], row
    if arg and path(arg).exists():
        return arg, None
    raise LookupError(f"no scanned workspace or card found for {arg!r}")


def set_steward(name, enabled, *, row=None):
    """Toggle steward mode ('watch this MR to merge') on a workspace card. Returns (card, ping_key_to_resolve)."""
    mr = (row or {}).get("mr") or {}
    with lock():
        c = load(name)
        sha = mr.get("sha") or c.get("sha") or ""
        target = mr.get("target_branch") or c.get("target_branch") or ""
        step = ((row or {}).get("next") or {}).get("step") or ""
        ping_key = (c.get("steward_drift") or {}).get("ping_key")
        if enabled:
            if wid := (row or {}).get("id"):
                if c.get("id") and c["id"] != wid:
                    raise ValueError("Steward workspace identity changed")
                c["id"] = wid  # enrollment can precede the first observation of this card
            was = bool(c.get("steward"))
            c["steward"] = True
            if not c.get("steward_drift"):  # never silently drop or overwrite an unconfirmed drift pause
                if not was or not c.get("steward_head"):
                    c["steward_head"] = sha
                    c["steward_reviewed_sha"] = sha
                if not was or not c.get("steward_target"):
                    c["steward_target"] = target
                c["steward_confirmed_prev"] = {}
            ag_state = ((row or {}).get("agent") or {}).get("state") or ""
            c["steward_last_agent_state"] = ag_state
            if ag_state in ("working", "waiting") and sha and not c.get("steward_expecting_from_sha"):
                c["steward_expecting_from_sha"] = sha
            ref = mr.get("ref") or c.get("mr_ref") or name
            append_activity(c, "Steward mode enabled", kind="steward", step=step, sha=sha, target=target,
                            detail=f"watching {ref} to merge")
            resolve_key = None
        else:
            c.pop("rereview_hold", None)
            c.update(steward=False, steward_head="", steward_target="", steward_reviewed_sha="",
                     steward_pending_rereview_sha="", steward_expecting_from_sha="",
                     steward_last_agent_state="", steward_drift=None, steward_confirmed_prev={})
            append_activity(c, "Steward mode disabled", kind="steward", step=step, sha=sha, target=target)
            resolve_key = ping_key
        save(c)
        return c, resolve_key


def confirm_drift(name, *, expected=None):
    """Confirm a pending head-SHA or target-branch drift on a workspace card. Returns (card, ping_key_to_resolve).

    Idempotent when no drift is pending: returns the current card and ``None`` without mutating state.
    When ``expected`` is given, confirms only if the pending drift still matches its full identity
    ``(kind, sha, target, old_value, ping_key, ts)``.
    """
    def _drift_sig(d):
        return (d.get("kind"), d.get("sha") or "", d.get("target") or "", d.get("old_value") or "", d.get("ping_key") or "", d.get("ts") or 0)

    with lock():
        c = load(name)
        drift = c.get("steward_drift")
        if not drift:
            return c, None
        if expected is not None and _drift_sig(drift) != _drift_sig(expected):
            return c, None
        kind, ping_key, now = drift.get("kind"), drift.get("ping_key"), int(time.time())
        prev = dict(c.get("steward_confirmed_prev") or {})
        prev["ts"] = now
        if ping_key:
            prev["ping_key"] = ping_key
        else:
            prev.pop("ping_key", None)
        if kind == "target_changed":
            new_target = drift.get("target") or c.get("steward_target") or ""
            if c.get("steward"):
                c["steward_target"] = new_target
                prev["target"] = drift.get("old_value") or ""
            else:
                c["steward_head"] = ""
                c["steward_target"] = ""
            msg = f"Confirmed target branch {new_target}"
        else:
            new_sha = drift.get("sha") or ""
            if c.get("steward"):
                c["steward_head"] = new_sha
                c["steward_reviewed_sha"] = ""
                c["steward_pending_rereview_sha"] = new_sha
                prev["sha"] = drift.get("old_value") or ""
            else:
                c["steward_head"] = ""
                c["steward_target"] = ""
            msg = f"Confirmed new head {new_sha[:8]}"
        c["steward_confirmed_prev"] = prev if c.get("steward") else {}
        c["steward_drift"] = None
        append_activity(c, msg, kind="confirm", sha=drift.get("sha") or "", target=drift.get("target") or "")
        save(c)
        return c, ping_key or ""


def _clear_steward_state(c, *, reset_activity=False):
    c.pop("full_send_wait", None)
    c.pop("rereview_hold", None)
    pk = (c.get("steward_drift") or {}).get("ping_key")
    if pk:
        c["stale_pings"] = merge(c.get("stale_pings", []), [pk])[:40]
    c.update(steward=False, steward_head="", steward_target="", steward_reviewed_sha="",
             steward_pending_rereview_sha="", steward_expecting_from_sha="",
             steward_last_agent_state="", steward_drift=None, steward_confirmed_prev={})
    if reset_activity:
        c["activity"] = []


def _flow_state(row, state):
    if row.get("_flow_launch"):
        return "working"
    if state not in ("done", "parked", "human", "approval") and (row.get("agent") or {}).get("state") == "working":
        return "working"
    if state == "ci":
        state = (row.get("mr") or {}).get("ci_phase") or "ci"
    return state if state in diag.FLOW_STATES else "other"


def _flow_edge(flow, row, state, now):
    """A harness can date the change of working spell between two scans, including a pause for input."""
    agent = row.get("agent") or {}
    since = agent.get("state_since")
    if (not row.get("_flow_launch") and "working" in (state, flow["state"])
            and (agent.get("state") == "working") == (state == "working")
            and isinstance(since, int) and flow["at"] <= since // 1000 <= now):
        return since // 1000
    return None


def _publication_time(row, prior):
    """The first push is keyed by its own SHA, subsequent pushes by the previous remote tip."""
    import audit  # noqa: PLC0415
    mr = row["mr"]
    if row.get("path") and row.get("project") and row.get("branch"):
        with contextlib.suppress(OSError):
            receipt = audit.cached(row["path"], prior or mr["sha"], action="push") or {}
            if (receipt.get("new_sha") == mr["sha"] and receipt.get("iid") in (None, mr.get("iid"))
                    and receipt.get("source") == row["branch"] and receipt.get("target") == mr.get("target_branch")
                    and receipt.get("project") == row["project"] and receipt.get("forge") == row.get("forge")):
                return receipt.get("ts")
    return None


def _flow_publication(card, flow, row, now):
    """Only an audited receipt or an observed head change dates a publication. Unpublished work can span several waits."""
    mr = row.get("mr") or {}
    sha = mr.get("sha")
    changed = sha and flow.get("sha") and sha != flow["sha"]
    receipt = _publication_time(row, flow.get("sha")) if sha and sha != flow.get("sha") else None
    lower = flow["at"] if changed else 1
    published = int(receipt) if isinstance(receipt, int | float) and lower <= receipt <= now else None
    if sha:
        flow["sha"] = sha
        if changed:
            flow["published"] = now
            append_activity(card, "Published a new head", kind="published", sha=sha, target=mr.get("target_branch"))
        if published:
            flow["published"] = published
    local = row.get("_unpublished")
    cutoff = published if published and published >= flow.get("unpublished_since", now) else None
    until = cutoff or now
    elapsed = max(0, until - max(flow["at"], flow.get("unpublished_since", now)))
    flow["unpublished_secs"] += elapsed
    if local is False or cutoff or changed:
        flow.pop("unpublished_since", None)
    if local is True:
        flow.setdefault("unpublished_since", now)
    return elapsed


def _verify_reason(mr):
    v = mr["verify"] if isinstance(mr, dict) and isinstance(mr.get("verify"), dict) else {}
    if not v:
        return "initial"
    if v.get("pins_changed"):
        return "new_scenarios"
    if v.get("verdict") in ("fail", "uncertain") and v.get("stale"):
        return "after_fix"
    return "new_head" if v.get("stale") else "same_head"


def _flow_attempts(card, row, flow):
    """Carry earlier turns across goal changes, but charge each live attempt once, including quota refunds."""
    import conflict_radar  # noqa: PLC0415
    recovery = card.get("conflict_recovery") or {}
    if recovery and recovery.get("key") == conflict_radar.assignment(row, flow["generation"]):
        last = flow.get("recovery") or {}
        if last.get("key") != recovery["key"]:
            last = {}
        for key in ("attempts", "repeats"):
            flow[key] += recovery[key] - last.get(key, 0)
        flow["recovery"] = {k: recovery[k] for k in ("key", "attempts", "repeats")}


def _flow_split(flow, old, state, at, since, now):
    """Resolve the split point (old_owner, edge) between the prior sample and now."""
    edge = now if since is None else since
    if old == state == "working" and since is not None and at < since:
        if flow.get("launch_pending"):
            # Launch was recorded before the agent started working; the gap before state_since wasn't work.
            old = "other"
            if flow["windows"][-1][0] == at:
                flow["windows"].pop()
            flow["windows"].append([at, old])
        else:
            # Already actively working: a brief activity pause can reset state_since without ending the spell.
            edge = now
    return old, edge


_MERGE_WAIT_ACTIONS = frozenset({
    "merge status checking",
    "merge status unchecked",
    "merge status preparing",
})


def _flow_ready(before, flow, mr, nxt, now):
    """Stay ready while a ready merge waits in a forge merge queue or in-progress merge on the same head."""
    sha_changed = bool(mr.get("sha") and before.get("sha") and mr.get("sha") != before.get("sha"))
    same_ready = bool(before.get("ready")) and not sha_changed
    step, owner, action = nxt.get("step"), nxt.get("owner"), nxt.get("action") or ""
    if same_ready and (mr.get("state") == "locked" or (step == "no_conflicts" and owner == "ci")):
        ready = True
    elif step != "merge":
        ready = False
    elif owner == "greenlight" or action == "in GitHub's merge queue":
        ready = True
    else:
        ready = same_ready and owner == "ci" and action in _MERGE_WAIT_ACTIONS
    if ready:
        if not before.get("ready") or sha_changed:
            flow["ready_at"] = now
    else:
        flow.pop("ready_at", None)
    return ready


def record_flow(card, row, state, now):
    """Under the card lock, charge each second to one observed Full send state. Rescans never replay the prior interval."""
    generation = row.get("_fs_generation")
    mr = row.get("mr") or {}
    iid = mr.get("iid")
    state = _flow_state(row, state)
    flow = card.get("flow") or {}
    if not generation:
        return False
    if generation != flow.get("generation") or (iid and flow.get("iid") not in (iid, None)):
        if flow.get("generation") and flow.get("state") not in (None, "done"):
            record_flow(card, {"_fs_generation": flow["generation"], "_unpublished": False}, "done", max(now, flow["at"]))
        flow = {"generation": generation, "start": now, "at": now, "state": state, "seconds": {}, "unpublished_secs": 0,
                "attempts": 0, "repeats": 0, "rounds": {}, "windows": [[now, state]]}
    elif now < flow["at"] or flow["state"] == "done":
        return False
    before = flow.copy()
    flow["iid"] = iid or flow.get("iid")
    old, at = flow["state"], flow["at"]
    since = _flow_edge(flow, row, state, now)
    old, edge = _flow_split(flow, old, state, at, since, now)
    if state != old:
        flow["windows"] = [*flow["windows"], [edge, state]][-CAPS["activity"]:]
    for owner, elapsed in ((old, edge - at), (state, now - edge)):
        if elapsed:
            flow["seconds"][owner] = flow["seconds"].get(owner, 0) + elapsed
    local_secs = _flow_publication(card, flow, row, now)
    reason = None
    if row.get("_flow_launch"):
        flow["work_base"] = flow["seconds"].get("working", 0)
        if row["_flow_launch"] == "verify":
            reason = _verify_reason(mr)
            flow["rounds"][reason] = flow["rounds"].get(reason, 0) + 1
    _flow_attempts(card, row, flow)
    if state != "working" or (row.get("agent") or {}).get("state") == "working":
        flow.pop("launch_pending", None)
    elif row.get("_flow_launch"):
        flow["launch_pending"] = True
    nxt = row.get("next") or {}
    flow.update(at=now, state=state, ready=_flow_ready(before, flow, mr, nxt, now))
    if before == flow and not reason:
        return False
    card["flow"] = flow
    diag.event("flow", ts=now, ws_h=diag.h(card["ws"]), state=old, to=state, secs=now - at, tail_secs=now - edge,
               generation_h=diag.h(generation), observed=flow["start"], ready=flow["ready"], ready_at=flow.get("ready_at"),
               recovery_h=diag.h((flow.get("recovery") or {}).get("key")), local="unpublished_since" in flow,
               live=state != "done" and (state != "working" or (row.get("agent") or {}).get("state") == "working"),
               unpublished_secs=local_secs, publication_age=now - flow["published"] if "published" in flow else None,
               attempts=flow["attempts"] - before.get("attempts", 0), repeats=flow["repeats"] - before.get("repeats", 0),
               reason=reason)
    return True


def _note_agent_done(c, row, sha, target):
    """Charge only work since this turn's launch or the previous completion, including the last unrecorded interval."""
    d = next((x for x in c.get("dispatches") or [] if not x.get("pending")), None) or {}
    last = next((e.get("ts", 0) for e in c.get("activity") or [] if e.get("kind") == "agent_done"), 0)
    if not isinstance(d.get("ts"), int | float) or d["ts"] <= last:
        d = {}
    now = int(time.time())
    secs = now - d["ts"] if d else None
    flow = c.get("flow") or {}
    if flow and flow["generation"] == (row.get("_fs_generation") or fullsend.generation(row)):
        total = flow["seconds"].get("working", 0)
        if flow["state"] == "working":
            total += max(0, (_flow_edge(flow, row, "other", now) or now) - flow["at"])
        secs = total - flow.get("work_base", 0)
        flow["work_base"] = total
    agent = d.get("agent") or (row.get("agent") or {}).get("type") or "agent"
    busy = None
    if d and row.get("path"):
        from dash_rpc import transcripts  # noqa: PLC0415

        busy = transcripts.busy_string(row["path"], d["ts"], now) or None
    append_activity(c, f"{agent} finished {d.get('step') or 'its turn'}", kind="agent_done", step=d.get("step") or "",
                    sha=sha, target=target or "", agent=agent, model=d.get("model"), effort=d.get("effort"),
                    secs=secs, busy=busy)


def _observe_steward(c, row, old_mr, new_mr, sha, target):
    """Maintain steward mode baselines and agent-completion re-review triggers on card observe."""
    if old_mr is not None and new_mr != old_mr:
        _clear_steward_state(c, reset_activity=True)
        return
    mr = row.get("mr") or {}
    if mr.get("state") in ("merged", "closed"):
        was_steward = bool(c.get("steward"))
        if was_steward or c.get("steward_drift") or c.get("steward_head") or c.get("steward_target"):
            _clear_steward_state(c)
        if was_steward:
            append_activity(c, f"MR {mr['state']} — steward finished", kind="steward", step="done", sha=sha, target=target or "")
        return
    if not c.get("steward"):
        return
    if sha and not c.get("steward_head"):
        c["steward_head"] = sha
        c["steward_reviewed_sha"] = c.get("steward_reviewed_sha") or sha
    if target and not c.get("steward_target"):
        c["steward_target"] = target
    ag_state = (row.get("agent") or {}).get("state") or "none"
    if ag_state in ("working", "waiting") or (c.get("flow") or {}).get("state") == "working" or c.get("steward_last_agent_state") == "working":
        if gen := fullsend.generation(row):
            state = {"working": "working", "waiting": "human"}.get(ag_state, "other")
            record_flow(c, {**row, "_fs_generation": gen}, state, int(time.time()))
    if ag_state in ("working", "waiting"):
        if ag_state == "working":
            c["steward_last_agent_state"] = "working"
        if sha and not c.get("steward_expecting_from_sha"):
            c["steward_expecting_from_sha"] = sha
        return
    agent_done = c.get("steward_last_agent_state") == "working" or (
        bool(c.get("steward_expecting_from_sha")) and bool(sha) and sha != c.get("steward_reviewed_sha")
    )
    if c.get("steward_last_agent_state") == "working" and ag_state not in ("working", "waiting"):
        _note_agent_done(c, row, sha, target)
    if agent_done and sha:
        c["steward_pending_rereview_sha"] = sha
        c["steward_head"] = sha
        c["steward_expecting_from_sha"] = ""
    elif c.get("steward_expecting_from_sha"):
        c["steward_expecting_from_sha"] = ""
    c["steward_last_agent_state"] = ag_state


# ---- observe: a scan row → its card


def git(p, *args):
    try:
        r = subprocess.run(["git", "-C", p, *args], capture_output=True, text=True, errors="backslashreplace", timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def base_ref(p, mr):
    """The ref a branch is measured against: <base_remote>/<its MR's target>, else the remote's default branch."""
    refs = ade_common.target_refs(p, mr["target_branch"]) if mr.get("target_branch") else ade_common.default_branch_refs(p)
    return next((ref for ref in refs if (git(p, "rev-parse", "--verify", "-q", ref) or "").strip()), None)


def touched(row, prior=(), prior_dirty=(), prior_committed=None, with_dirty=False):
    p = row.get("path") or ""
    if not os.path.isdir(p):
        return None
    base = base_ref(p, row.get("mr") or {})
    status_out = git(p, "status", "--porcelain", "-z", "--untracked-files=all")
    diff = git(p, "diff", "--name-only", "-z", f"{base}...HEAD") if base else ""
    if diff is None or status_out is None:
        return None  # a failed Git read is not an empty changed-file list
    committed = [x for x in diff.split("\0") if x] if base else list(prior_committed if prior_committed is not None else [x for x in prior if x not in prior_dirty])
    status = status_out.split("\0")
    dirty = []
    i = 0
    while i < len(status) and status[i]:
        entry = status[i]
        if len(entry) > 3:
            dirty.append(entry[3:])
        i += 2 if any(x in entry[:2] for x in "RC") else 1  # -z lists a rename's source after its destination
    files = merge(committed, dirty)
    return (files, committed, dirty) if with_dirty else files


def risks(row):
    mr, nxt, out = row.get("mr") or {}, row.get("next") or {}, []
    if mr.get("pipeline") == "failed":
        jobs = ", ".join(j.get("name", "?") for j in (mr.get("failed_jobs") or [])[:5])
        out.append(f"CI failed{': ' + jobs if jobs else ''}")
    if mr.get("conflicts"):
        out.append("merge conflicts")
    if mr.get("threads"):
        out.append(f"{mr['threads']} unresolved thread(s)")
    act = nxt.get("action") or ""
    if "logged out" in act:
        out.append("agent logged out")
    if "out of tokens" in act:
        out.append(act[act.index("[") + 1:].rstrip("]") if "[" in act else "agent out of tokens")
    goal_words = row.get("goal") or ""
    if mr.get("title") and not re.search(r"(?:\(|[—–-]\s*)\s*(?:hold|do ?n[o'’]t merge)\b", mr["title"], re.I):
        header = re.compile(rf"^((?:Merge|Review)\s+[#!]\d+:\s*){re.escape(mr['title'].strip())}"
                            r"(?=[.!?]?(?:$|\n)|\s+\((?!until\b)|\s+[—–-]\s+)", re.I)
        goal_words = header.sub(r"\1", goal_words, count=1)
    if (row.get("_intents") or {}).get("is_held") or re.search(r"(?<![\w-])(?:hold|do ?n[o'’]t merge)(?![\w-])", goal_words, re.I):
        out.append("goal says hold: no merge")
    if nxt.get("owner") == "me":
        out.append(f"waiting on the user: {act[:160]}")
    return out


def stage_of(row):
    nxt, life = row.get("next") or {}, row.get("life") or {}
    at = life.get("at")
    return f"{f'{at} ' if at else ''}{nxt.get('step', '?')}/{nxt.get('owner', '?')}"


def contract(row):
    """The goal and completion criteria shared by manual and orchestrated handoffs."""
    goal, mr = row.get("goal") or "", row.get("mr") or {}
    if not mr:
        return goal and f"{goal} (done when the goal is met; a free-form goal has no MR)"
    try:
        import greenlight
        name, steps = greenlight.lifecycle(row["project"])
    except Exception:
        name, steps = "lifecycle", []
    verb = "merges" if mr.get("role") == "author" else "is reviewed (approved or threads left)"
    ref = mr.get("ref") or (f"!{mr['iid']}" if mr.get("iid") else "")
    return f"{goal or mr.get('title') or ''} — done when {ref} {verb} through {name}" + (f" ({', '.join(steps)})" if steps else "")


def answered(recs, row, since=0, allow_untagged=True):
    """The user's answers about this workspace, newest first: 'question → answer'."""
    out = []
    for r in recs:
        at = r.get("answered")
        if at is None or (at == 0 and at is not False):
            at = r.get("ts", 0)  # legacy answers can have a zero timestamp
        if isinstance(at, bool) or not isinstance(at, int | float) or not 0 <= at < 10**11:
            continue  # malformed epoch seconds cannot order answers or establish recency
        targets = [r] + (r.get("workspaces") or [])
        mr_ref = (row.get("mr") or {}).get("ref")
        matched = False
        for t in targets:
            identified = t.get("worktree_id") == row["id"] and t.get("mr") == mr_ref and \
                (not t.get("repo", r.get("repo")) or t.get("repo", r.get("repo")) == row.get("project"))
            if not identified:  # a name-only historical answer cannot prove which worktree received it
                continue
            goal_tag = t.get("goal", r.get("goal"))
            if goal_tag is not None and goal_tag != row.get("goal"):
                continue
            answer_sha = t.get("sha", r.get("sha"))
            if answer_sha and answer_sha != (row.get("mr") or {}).get("sha"):
                continue
            if (t.get("target_branch", r.get("target_branch")) or "") != ((row.get("mr") or {}).get("target_branch") or ""):
                continue  # an unscoped historical approval cannot authorize a different target
            if mr_ref is None and t.get("branch", r.get("branch")) != row.get("branch"):
                continue  # a free-form answer belongs to the branch on which it was asked
            if goal_tag is None and (not allow_untagged or at < since):
                continue
            matched = True
            break
        if r.get("answer") and matched:
            q = " ".join((r.get("question") or "").split())
            out.append((at, f"{q[:140]} → {' '.join(str(r['answer']).split())[:120]}"))
    return [t for _, t in sorted(out, reverse=True)]


def decision_records():
    try:
        import decisions as _decisions  # noqa: PLC0415
        if _state() == _decisions.STATE:
            return _decisions.load()
    except Exception:  # noqa: BLE001
        pass
    f = _state() / "decisions.jsonl"
    try:
        lines = f.read_text().splitlines()
    except OSError:
        return []
    records = []
    for line in lines:
        if line.strip():
            with contextlib.suppress(ValueError):
                records.append(json.loads(line))
    return records


def _step(stage):
    """The lifecycle step in a stage string ("4.3 threads/agent" -> "threads")."""
    return (stage or "").split(" ")[-1].split("/")[0]


def step_since(transitions, step):
    """When the run of `step` that ends at the newest transition began (transitions are newest first), or None."""
    since = None
    for t in transitions:
        if _step(t.get("to")) != step:
            break
        since = t.get("ts")
    return since


def emit_step_move(row, transitions, old_stage, new_stage, now):
    """One `step_move` diag event when a workspace leaves a step: how long it sat there (diag.py bench's dwell times).
    Never raises; the names go hashed, a custom step as "custom" plus its hash."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import diag
        old, new = _step(old_stage), _step(new_stage)
        since = step_since(transitions, old)
        step_tok, step_h = diag.step_token(old)
        path = row.get("path")
        diag.event("step_move", ws_h=diag.h(row.get("name")), repo_h=diag.h(row.get("project")),
                   branch_h=diag.h(row.get("branch")),  # the outcome ledger tells a switched checkout's moves apart
                   wt_h=diag.h(os.path.realpath(path)) if path else None,
                   step=step_tok, step_h=step_h, to=diag.step_token(new)[0],
                   secs=max(0, now - since) if isinstance(since, int | float) else None)
    except Exception:  # noqa: BLE001 - the trail never breaks the card
        pass


def _situation_of(row):
    mr = row.get("mr") or {}
    sha = mr.get("sha") or ""
    failed_jobs = sorted([str(j.get("stage") or ""), str(j.get("name") or "")] for j in mr.get("failed_jobs") or [])
    return [row.get("next", {}).get("step"), failed_jobs, mr.get("threads"),
            mr.get("iid"), sha, mr.get("threads_fingerprint"), mr.get("target_branch")]


def _situation_differs(c, row, old_situation, new_situation, goal_changed):
    if len(old_situation) < 3:
        return True
    old_target = old_situation[6] if len(old_situation) > 6 else c.get("target_branch")
    new_target = new_situation[6]
    new_key = f"{row.get('forge')}:{row.get('project')}:{new_situation[3]}:{new_target}"
    archive = c.get("mr_archive") if isinstance(c.get("mr_archive"), dict) else {}
    mr_changed = bool(len(old_situation) > 3 and (
        old_situation[3] != new_situation[3] and
        (old_situation[3] is not None or goal_changed or new_key in archive) or
        old_situation[3] is not None and new_situation[3] is not None and old_target != new_target or
        c.get("project") != row.get("project") or
        c.get("forge") and c.get("forge") != row.get("forge")))
    return bool(
        old_situation[0] != new_situation[0] or
        (new_situation[1] and old_situation[1] and old_situation[1] != new_situation[1]) or
        (new_situation[2] is not None and old_situation[2] is not None and old_situation[2] != new_situation[2]) or
        mr_changed or
        len(old_situation) > 4 and old_situation[4] != new_situation[4] or
        (old_situation[5] if len(old_situation) > 5 else None) != new_situation[5] or
        old_target != new_target
    )


def would_reset(c, row):
    """Read-only check: True when observe(row) would set _state_reset and clear card['forks']."""
    if not isinstance(c, dict):
        return True
    stage = stage_of(row)
    source = row.get("goal") or ""
    last_stage = c.get("last_stage") or ""
    step_changed = bool(last_stage and last_stage != stage and _step(last_stage) != _step(stage))
    branch_changed = bool(c.get("branch") and c["branch"] != row.get("branch"))
    goal_changed = bool(last_stage and c.get("goal_source", source) != source and not row.get("_goal_backfill"))
    raw_old = c.get("situation_source")
    try:
        old_situation = json.loads(raw_old) if raw_old else None
    except (TypeError, ValueError):
        return True
    if old_situation is not None and not isinstance(old_situation, list):
        return True
    new_situation = _situation_of(row)
    if old_situation and len(old_situation) > 3 and old_situation[3] is not None and not new_situation[3] and \
            row.get("next", {}).get("step") == "error":
        return False
    if step_changed or goal_changed or branch_changed:
        return True
    if not old_situation:
        return False
    return _situation_differs(c, row, old_situation, new_situation, goal_changed)


_GOAL_ARCHIVE_FIELDS = ("decisions_made", "noted_decisions", "failed_approaches", "noted_risks")
_MR_ARCHIVE_FIELDS = (
    "decisions_made", "noted_decisions", "failed_approaches", "noted_risks", "touched_files",
    "touched_committed", "touched_dirty", "current_hypothesis", "hypothesis_by", "hypothesis_stage",
    "dispatches", "forks",
)


def _verify_scan_current(row):
    if not row.get("_scan_id"):
        return
    try:
        st = _state()
        marker = (st / "scan_id").read_text().split()
        current_inode = str((st / "last.json").stat().st_ino)
    except OSError:
        marker, current_inode = [], ""
    if len(marker) == 2 and marker == [row["_scan_id"], current_inode]:
        return
    try:
        snapshot = json.loads((_state() / "last.json").read_text())
    except (OSError, ValueError):
        snapshot = {}
    if snapshot.get("scan_id") != row["_scan_id"]:
        raise RuntimeError("scan superseded before card update")


def _trim_archive(archive, cap=8):
    while len(archive) > cap:
        archive.pop(next(iter(archive)))


def _archive_card_state(c, old_situation, old_mr, old_key, new_situation, *, goal_changed, branch_changed, mr_changed, mr_goal_changed):
    if mr_goal_changed:
        archive = c.setdefault("mr_goal_archive", {})
        archive[f"{old_key}:{digest(c.get('goal_source') or '')}"] = {
            f: copy.deepcopy(c.get(f)) for f in _GOAL_ARCHIVE_FIELDS
        } | {"sha": c.get("sha")}
        _trim_archive(archive)
    if old_situation and old_mr is None and (goal_changed or branch_changed or mr_changed or new_situation[3] is not None):
        archive = c.setdefault("goal_archive", {})
        gkey = digest(json.dumps([c.get("forge"), c.get("project"), c.get("branch"), c.get("goal_source") or ""]))
        archive[gkey] = {f: copy.deepcopy(c.get(f)) for f in _GOAL_ARCHIVE_FIELDS}
        _trim_archive(archive)
    if mr_changed:
        archive = c.setdefault("mr_archive", {})
        if old_situation[3] is not None:
            archive[old_key] = {f: copy.deepcopy(c.get(f)) for f in _MR_ARCHIVE_FIELDS} | {"goal_source": c.get("goal_source")}
            garch = c.setdefault("mr_goal_archive", {})
            garch[f"{old_key}:{digest(c.get('goal_source') or '')}"] = {
                f: copy.deepcopy(c.get(f)) for f in _GOAL_ARCHIVE_FIELDS
            } | {"sha": c.get("sha")}
            _trim_archive(garch)
        _trim_archive(archive)


def _restore_mr_archive(c, row, new_key, new_situation, source, sha, now, step_changed):
    unresolved_launches = [d for d in c["dispatches"] if d.get("pending")]
    previous = c["mr_archive"].get(new_key, {})
    for field in _MR_ARCHIVE_FIELDS:
        skip = field in ("dispatches", "forks") or (step_changed and field in ("current_hypothesis", "hypothesis_by", "hypothesis_stage"))
        restored = None if skip else previous.get(field)
        default: object = {} if field == "forks" else "" if field in ("current_hypothesis", "hypothesis_by", "hypothesis_stage") else []
        c[field] = copy.deepcopy(restored if restored is not None else default)
    c["dispatches"] = unresolved_launches + c["dispatches"]
    if new_situation[3] is not None:
        goal_previous = c.get("mr_goal_archive", {}).get(f"{new_key}:{digest(source)}")
        if goal_previous or previous.get("goal_source") != source:
            for field in _GOAL_ARCHIVE_FIELDS:
                c[field] = copy.deepcopy((goal_previous or {}).get(field) or [])
        if (goal_previous or previous).get("sha") != sha:
            c["decisions_made"] = list(c.get("noted_decisions") or [])
    else:
        gkey = digest(json.dumps([row.get("forge"), row.get("project"), row.get("branch"), source]))
        prev_free = c.get("goal_archive", {}).get(gkey, {})
        for field in _GOAL_ARCHIVE_FIELDS:
            c[field] = copy.deepcopy(prev_free.get(field) or [])
        c["goal_started_at"] = now


def _apply_state_reset(c, row, old_situation, new_situation, new_key, source, sha, now, flags):
    if flags["goal"] or flags["branch"] or flags["mr"]:
        c.pop("full_send_wait", None)
    if flags["goal"] or flags["branch"] or flags["mr"] or (c.get("rereview_hold") or {}).get("sha") != sha:
        c.pop("rereview_hold", None)
    c["stale_pings"] = merge(c.get("stale_pings", []), [v["ping_key"] for v in c["forks"].values() if v.get("ping_key")])[:40]
    if flags["step"] or flags["goal"] or flags["branch"] or flags["mr"]:
        c["handoff_epoch"] = uuid.uuid4().hex
        c["dispatches"] = [
            d for d in c["dispatches"]
            if d.get("pending") or (sha and not flags["mr"] and not flags["goal"] and d.get("sig") == f"rereview@{sha}")
            # a publish turn's limit is per PR head, whatever step the scan shows in between
            or (not flags["mr"] and not flags["goal"] and not flags["branch"] and str(d.get("sig") or "").startswith(PUBLICATION))
        ]
        c["current_hypothesis"] = ""
        c.pop("hypothesis_by", None)
        c.pop("hypothesis_stage", None)
    c["forks"] = {}
    if old_situation and len(old_situation) > 4 and old_situation[4] != new_situation[4]:
        c["decisions_made"] = list(c.get("noted_decisions") or [])
    if flags["mr"]:
        _restore_mr_archive(c, row, new_key, new_situation, source, sha, now, flags["step"])
    elif flags["freeform"]:
        gkey = digest(json.dumps([row.get("forge"), row.get("project"), row.get("branch"), source]))
        prev_free = c["goal_archive"].get(gkey, {})
        for field in _GOAL_ARCHIVE_FIELDS:
            val = prev_free.get(field)
            c[field] = copy.deepcopy(val if val is not None else [])
        c["goal_started_at"] = now
    elif flags["mr_goal"]:
        prev_goal = c["mr_goal_archive"].get(f"{new_key}:{digest(source)}", {})
        for field in _GOAL_ARCHIVE_FIELDS:
            c[field] = copy.deepcopy(prev_goal.get(field) or [])
        if prev_goal.get("sha") != sha:
            c["decisions_made"] = list(c.get("noted_decisions") or [])


def _sync_published_card_key(row, published_key, key):
    if published_key == key or not row.get("_scan_id"):
        return
    try:
        snapshot = json.loads((_state() / "last.json").read_text())
        if snapshot.get("scan_id") != row["_scan_id"]:
            return
        changed = False
        for published in snapshot.get("rows", []):
            if published.get("id") == row["id"] and published.get("card") == published_key:
                published["card"] = key
                changed = True
        if not changed:
            return
        st = _state()
        tmp = st / f"last.card.{uuid.uuid4().hex}.json"
        scan_id_tmp = st / f"scan_id.card.{uuid.uuid4().hex}"
        try:
            tmp.write_text(json.dumps(snapshot))
            tmp.replace(st / "last.json")
            scan_id_tmp.write_text(f"{row['_scan_id']} {(st / 'last.json').stat().st_ino}")
            scan_id_tmp.replace(st / "scan_id")
        finally:
            tmp.unlink(missing_ok=True)
            scan_id_tmp.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass  # the card is saved; a later scan can repair an unavailable snapshot


def _situation_changed(c, old_situation, new_situation, mr_changed):
    if not old_situation:
        return False
    changed = (
        old_situation[0] != new_situation[0]
        or (new_situation[1] and old_situation[1] and old_situation[1] != new_situation[1])
        or (new_situation[2] is not None and old_situation[2] is not None and old_situation[2] != new_situation[2])
        or mr_changed
        or (len(old_situation) > 4 and old_situation[4] != new_situation[4])
        or (old_situation[5] if len(old_situation) > 5 else None) != new_situation[5]
    )
    return bool(changed or (old_situation[6] if len(old_situation) > 6 else c.get("target_branch")) != new_situation[6])


def _detect_card_changes(c, row, old_situation, new_situation, stage, source):
    moved = c["last_stage"] != stage
    step_changed = bool(moved and c["last_stage"] and c["last_stage"].split(" ")[-1].split("/")[0] != stage.split(" ")[-1].split("/")[0])
    branch_changed = bool(c.get("branch") and c["branch"] != row.get("branch"))
    goal_changed = bool(c["last_stage"] and c.get("goal_source", source) != source and not row.get("_goal_backfill"))
    old_target = old_situation[6] if old_situation and len(old_situation) > 6 else c.get("target_branch")
    new_target = new_situation[6]
    old_key = f"{c.get('forge') or row.get('forge')}:{c.get('project')}:{old_situation[3]}:{old_target}" if old_situation and len(old_situation) > 3 else ""
    new_key = f"{row.get('forge')}:{row.get('project')}:{new_situation[3]}:{new_target}"
    mr_changed = bool(old_situation and len(old_situation) > 3 and (
        old_situation[3] != new_situation[3] and (old_situation[3] is not None or goal_changed or new_key in c.get("mr_archive", {}))
        or old_situation[3] is not None and new_situation[3] is not None and old_target != new_target
        or c.get("project") != row.get("project")
        or c.get("forge") and c.get("forge") != row.get("forge")
    ))
    old_mr = old_situation[3] if old_situation and len(old_situation) > 3 else None
    flags = {
        "moved": moved, "step": step_changed, "branch": branch_changed, "goal": goal_changed,
        "mr": mr_changed, "freeform": bool((goal_changed or branch_changed) and old_mr is None and new_situation[3] is None),
        "mr_goal": bool(goal_changed and old_mr is not None and not mr_changed),
    }
    return flags, old_mr, old_key, new_key, new_target


def _resolve_observe_touch(row, touch_prior, same_files_scope, precomputed):
    if precomputed is not _UNSET:
        return precomputed
    return touched(
        row, touch_prior["touched_files"] if same_files_scope else [],
        touch_prior.get("touched_dirty", []) if same_files_scope else [],
        touch_prior.get("touched_committed") if same_files_scope else [], with_dirty=True,
    )


def _record_stage_activity(card, stage, sha, target, now):
    """Include temporary GitHub checks in the timeline without moving the assignment."""
    last = next((e for e in card.get("activity", []) if e.get("kind") == "stage"), None)
    previous = card["last_stage"]
    entered = (card["transitions"] or [{}])[0].get("ts")
    if last:
        recorded = str(last.get("summary") or "").split(" → ")[-1]
        if recorded == previous or recorded.split(" ")[-1] == "no_conflicts/ci":
            previous, entered = recorded, last.get("ts")
    # A check can start after a new head arrived without changing the active step.
    revision_changed = last and sha and (last.get("sha"), last.get("target")) != (sha[:12], target or "")
    if stage == previous and not revision_changed:
        return False
    append_activity(card, f"{previous or '(new)'} → {stage}", kind="stage",
                    step=stage.split()[-1].split("/")[0], sha=sha, target=target or "",
                    secs=now - entered if isinstance(entered, int | float) and previous else None)
    return True


def observe(row, contract=None, recs=None, _precomputed_touch=_UNSET):
    """Refresh one card from a scan row. Returns (card, transition) where transition is (old stage, new stage) or None."""
    name, published_key = row["name"], row.get("card")
    touch_key = published_key or name
    touch_prior = load(touch_key)
    if row.get("rebase"):
        return touch_prior, None  # a detached checkout must not archive the assignment or its open decisions
    same_files_scope = (
        touch_prior.get("forge") == row.get("forge") and touch_prior.get("project") == row.get("project")
        and touch_prior.get("mr_ref") == (row.get("mr") or {}).get("ref", "")
        and touch_prior.get("branch") == row.get("branch")
        and touch_prior.get("target_branch") == (row.get("mr") or {}).get("target_branch")
    )
    touch = _resolve_observe_touch(row, touch_prior, same_files_scope, _precomputed_touch)
    with lock():
        _verify_scan_current(row)
        key = keyed([row])[0]["card"]
        c, now = load(key), int(time.time())
        touch_current = (
            key == touch_key and c.get("touched_files") == touch_prior.get("touched_files")
            and c.get("touched_committed") == touch_prior.get("touched_committed")
            and c.get("touched_dirty") == touch_prior.get("touched_dirty")
        )
        touch_scope_current = (
            c.get("forge"), c.get("project"), c.get("mr_ref"), c.get("branch"), c.get("target_branch")
        ) == (
            touch_prior.get("forge"), touch_prior.get("project"), touch_prior.get("mr_ref"),
            touch_prior.get("branch"), touch_prior.get("target_branch"),
        )
        stage, sha = stage_of(row), (row.get("mr") or {}).get("sha") or ""
        source = row.get("goal") or ""
        goal = contract if contract is not None else (c["goal_contract"] if c.get("goal_source") == source and c["goal_contract"] else source)
        failed_jobs = sorted([str(j.get("stage") or ""), str(j.get("name") or "")] for j in (row.get("mr") or {}).get("failed_jobs") or [])
        new_situation = [
            row.get("next", {}).get("step"), failed_jobs, (row.get("mr") or {}).get("threads"),
            (row.get("mr") or {}).get("iid"), sha, (row.get("mr") or {}).get("threads_fingerprint"),
            (row.get("mr") or {}).get("target_branch"),
        ]
        try:
            old_situation = json.loads(c.get("situation_source") or "null")
        except (TypeError, ValueError):  # a damaged card compares as a new one
            old_situation = None
        if old_situation and len(old_situation) > 3 and old_situation[3] is not None and not (row.get("mr") or {}).get("iid") and row.get("next", {}).get("step") == "error":
            row["_state_reset"], row["_mr_inconclusive"] = False, True
            return c, None
        flags, old_mr, old_key, new_key, new_target = _detect_card_changes(c, row, old_situation, new_situation, stage, source)
        # Recomputing mergeability on the same PR head must not erase attempts or invalidate an open decision.
        if (new_situation[0] == "no_conflicts" and row["next"].get("owner") == "ci" and sha and sha == c.get("sha")
                and not (flags["mr"] or flags["goal"] or flags["branch"])):
            row["_state_reset"], row["_mr_inconclusive"] = False, True
            if _record_stage_activity(c, stage, sha, new_target, now):
                save(c)
            return c, None
        _archive_card_state(
            c, old_situation, old_mr, old_key, new_situation,
            goal_changed=flags["goal"], branch_changed=flags["branch"], mr_changed=flags["mr"], mr_goal_changed=flags["mr_goal"],
        )
        sit_changed = _situation_changed(c, old_situation, new_situation, flags["mr"])
        if old_situation and old_situation[0] == new_situation[0] and not flags["mr"]:
            if not new_situation[1]:
                new_situation[1] = old_situation[1]
            if new_situation[2] is None:
                new_situation[2] = old_situation[2]
        row["_state_reset"] = bool(flags["step"] or flags["goal"] or flags["branch"] or sit_changed)
        row["_goal_changed"] = flags["goal"]
        if row["_state_reset"]:
            _apply_state_reset(c, row, old_situation, new_situation, new_key, source, sha, now, flags)
        assignment_goal = c.get("assignment_goal_source", c.get("goal_source") or "")
        c.update(id=row.get("id"), display_name=name, project=row.get("project"), forge=row.get("forge"), branch=row.get("branch"),
                 mr_ref=(row.get("mr") or {}).get("ref") or "", target_branch=(row.get("mr") or {}).get("target_branch"),
                 goal_contract=goal, goal_source=source, situation_source=json.dumps(new_situation))
        c["assignment_goal_source"] = assignment_goal if row.get("_goal_backfill") and touch_prior.get("id") else source
        _observe_steward(c, row, old_mr, new_situation[3], sha, new_target or "")
        _record_stage_activity(c, stage, sha, new_target, now)
        if flags["moved"]:
            prev_stage = c["last_stage"]
            if flags["step"]:
                emit_step_move(row, c["transitions"], prev_stage, stage, now)
            c["transitions"] = [{"ts": now, "from": prev_stage, "to": stage}] + c["transitions"]
            c["last_stage"] = stage
        if touch is not None and touch_current:
            c["touched_files"], c["touched_committed"], c["touched_dirty"] = touch
        elif touch is None and not same_files_scope and touch_current and touch_scope_current:
            c["touched_files"], c["touched_committed"], c["touched_dirty"] = [], [], []
        c["sha"] = sha
        if isinstance(row.get("overlaps"), list):
            c["overlaps"] = row["overlaps"]
        elif flags["branch"] or flags["mr"]:
            c["overlaps"] = []
        last = " ".join(((row.get("agent") or {}).get("last") or "").split())[-600:]
        if last and last != c.get("last_agent_message") and not (c.get("hypothesis_by") == "note" and c.get("hypothesis_stage") == stage):
            c.update(current_hypothesis=last, hypothesis_by="agent")
        c["last_agent_message"] = last
        c["derived_risks"] = risks(row)
        c["open_risks"] = merge(c["derived_risks"], c["noted_risks"])
        ours = c["decisions_made"]
        c["decisions_made"] = merge(
            answered(decision_records() if recs is None else recs, row,
                     c.get("goal_started_at", 0) if not (row.get("mr") or {}).get("iid") else 0,
                     not bool(c.get("goal_archive") or c.get("mr_goal_archive"))),
            ours, c.get("noted_decisions", []),
        )
        save(c)
        _sync_published_card_key(row, published_key, key)
        return c, (c["transitions"][0]["from"], stage) if flags["moved"] else None


def brief(c):
    """The handoff block a dispatch prompt carries. Bounded: BRIEF_CAP chars."""
    clip = lambda s, n: s if len(s) <= n else s[:n - 1] + "…"
    lines = lambda xs, n: clip("".join(f"\n  - {x}" for x in xs) or " (none)", n)
    files = c["touched_files"]
    text = (f"WORKSPACE STATE (handoff card {path(c['ws'])}). Keep it current as you learn: "
            f"`python3 {shlex.quote(str(stable_script("ws_state.py", __file__)))} set {shlex.quote(c['ws'])} --exact --if-situation {situation_token(c)} --hypothesis \"...\" --decision \"...\" --failed \"...\" --risk \"...\"`.\n"
            f"Goal contract: {clip(c['goal_contract'] or '(none)', 450)}\n"
            f"Last stage: {clip(c['last_stage'] or '(not scanned)', 120)}\n"
            f"Open risks:{lines(c['open_risks'][:8], 450)}\n"
            f"Touched files: {clip(', '.join(files[:25]) + (f' (+{len(files) - 25} more)' if len(files) > 25 else '') if files else '(none)', 300)}\n"
            f"Current hypothesis: {clip(c['current_hypothesis'] or '(none)', 350)}\n"
            f"Decisions made:{lines(c['decisions_made'][:8], 450)}\n"
            f"Failed approaches (don't repeat them):{lines(c['failed_approaches'][:6], 450)}")
    if c.get("ci_intel"):
        text += f"\nCI intel (greenlight's read of the failed jobs):{lines(c['ci_intel'][:6], 500)}"
    if c.get("ci_retries"):
        text += f"\nCI auto-retries (sha:job = times): {clip(', '.join(f'{k}={v}' for k, v in list(c['ci_retries'].items())[-5:]), 240)}"
    return text if len(text) <= BRIEF_CAP else text[:BRIEF_CAP - 1] + "…"


def summary(c, n=420):
    """One line for the chat's context."""
    parts = [c["last_stage"] and f"stage {c['last_stage']}", c["goal_contract"] and f"goal: {c['goal_contract'][:120]}",
             c["current_hypothesis"] and f"hypothesis: {c['current_hypothesis'][:140]}",
             c["failed_approaches"] and f"failed: {'; '.join(c['failed_approaches'][:2])[:140]}",
             c["open_risks"] and f"risks: {'; '.join(c['open_risks'][:3])[:140]}",
             c["decisions_made"] and f"decided: {c['decisions_made'][0][:120]}",
             c["touched_files"] and f"files: {', '.join(c['touched_files'][:6])}",
             c.get("overlaps") and "overlaps: " + "; ".join(f"{o.get('severity')} with {o.get('ws')}" for o in c["overlaps"][:3]
                                                           if isinstance(o, dict))]
    s = " · ".join(p for p in parts if p)
    return s if len(s) <= n else s[:n - 1] + "…"


# ---- the index


def tokens(text):
    source = (text or "").lower()
    return [t for t in TOKEN_RE.findall(re.sub(r"[-/.:#!]", " ", source) + " " + source.replace("-", "_"))
            if t not in STOP] + re.findall(r"(?<!\w)[#!](\d)(?!\d)", source)


def text_of(c):
    ov = [x for o in c.get("overlaps") or [] if isinstance(o, dict) for x in (o.get("severity") or "", o.get("ws") or "", o.get("branch") or "") if x]
    return " ".join([c["ws"], c.get("display_name") or "", c.get("project") or "", c.get("mr_ref") or "", c["goal_contract"], c["current_hypothesis"], c["last_stage"],
                     *c["decisions_made"], *c["failed_approaches"], *c["open_risks"], *c["touched_files"], *ov])


@contextlib.contextmanager
def index(db_path=None):
    d = _dir()
    d.mkdir(parents=True, exist_ok=True)
    target = Path(db_path) if db_path is not None else d / "index.sqlite"
    db = sqlite3.connect(target, timeout=10)
    try:
        db.execute("PRAGMA synchronous=NORMAL")
        db.executescript("CREATE TABLE IF NOT EXISTS docs (id TEXT PRIMARY KEY, kind TEXT, len INTEGER, stamp TEXT);"
                         "CREATE TABLE IF NOT EXISTS postings (term TEXT, doc TEXT, tf INTEGER, PRIMARY KEY (term, doc)) WITHOUT ROWID;"
                         "CREATE INDEX IF NOT EXISTS postings_doc ON postings (doc);"
                         "CREATE INDEX IF NOT EXISTS docs_kind ON docs (kind);"  # sync_memory reads the notes only
                         "CREATE TABLE IF NOT EXISTS stats (k TEXT PRIMARY KEY, v INTEGER);")
        if not db.execute("SELECT 1 FROM stats WHERE k = 'n'").fetchone():  # an index from before the counters: counted once
            n, total = db.execute("SELECT count(*), coalesce(sum(len), 0) FROM docs").fetchone()
            db.executemany("INSERT OR REPLACE INTO stats VALUES (?, ?)", [("n", n), ("total", total)])
            db.commit()
        with db:
            yield db
    finally:
        db.close()


def bump(db, dn, dlen):
    """Keep the doc count and total length so a query never aggregates over every doc."""
    db.execute("UPDATE stats SET v = v + ? WHERE k = 'n'", (dn,))
    db.execute("UPDATE stats SET v = v + ? WHERE k = 'total'", (dlen,))


def stats(db):
    d = dict(db.execute("SELECT k, v FROM stats").fetchall())
    return d.get("n", 0), d.get("total", 0)


def put(db, doc, kind, text, stamp=""):
    drop(db, doc)
    toks = tokens(text)
    tf: dict = {}
    for t in toks:
        tf[t] = tf.get(t, 0) + 1
    db.executemany("INSERT INTO postings VALUES (?, ?, ?)", [(t, doc, n) for t, n in tf.items()])
    db.execute("INSERT INTO docs VALUES (?, ?, ?, ?)", (doc, kind, len(toks), stamp))
    bump(db, 1, len(toks))


def drop(db, doc):
    old = db.execute("SELECT len FROM docs WHERE id = ?", (doc,)).fetchone()  # O(log N): the primary key
    db.execute("DELETE FROM postings WHERE doc = ?", (doc,))
    if old:
        db.execute("DELETE FROM docs WHERE id = ?", (doc,))
        bump(db, -1, -old[0])


def note_text(f):
    try:
        return f.read_text(errors="replace")
    except OSError:
        return ""


def sync_memory(db):
    """Index edited, new and deleted memory notes. O(M) stats."""
    have = dict(db.execute("SELECT id, stamp FROM docs WHERE kind = 'note'").fetchall())
    seen = set()
    for f in sorted(MEMORY.glob("*.md")) if MEMORY.is_dir() else []:
        if f.name.casefold() == "memory.md":
            continue
        doc, st = "note:" + f.name, f.stat()
        stamp = f"{st.st_mtime_ns}:{st.st_size}"
        seen.add(doc)
        if have.get(doc) != stamp:
            put(db, doc, "note", f.stem.replace("-", " ") + " " + note_text(f), stamp)
    for doc in set(have) - seen:
        drop(db, doc)


def reindex():
    d = _dir()
    fresh = d / f"index.{uuid.uuid4().hex}.sqlite"
    target = d / "index.sqlite"
    try:
        with index(fresh) as db:
            for f in sorted(d.glob("*.json")):
                with contextlib.suppress(OSError, ValueError, KeyError):
                    raw = json.loads(f.read_text())
                    if not isinstance(raw, dict):
                        continue
                    c = _decode_card(f.stem, (json.dumps(raw), None))
                    put(db, "card:" + c["ws"], "card", text_of(c))
            sync_memory(db)
            count = stats(db)[0]
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        os.replace(fresh, target)
        for suffix in ("-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        return count
    finally:
        fresh.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            Path(f"{fresh}{suffix}").unlink(missing_ok=True)


def search(db, query, k=5, kinds=("card", "note"), allow=None):
    """[(score, doc id)], best first. allow: card names that may be returned (the chat's window); notes always may."""
    terms = list(dict.fromkeys(tokens(query)))[:32]
    n, total = stats(db)  # kept counters: no aggregate over every doc
    if not terms or not n:
        return []
    avg = total / n or 1
    ph = ",".join("?" * len(terms))
    df = dict(db.execute(f"SELECT term, count(*) FROM postings WHERE term IN ({ph}) GROUP BY term", terms).fetchall())  # noqa: S608
    useful = ([t for t in terms if df.get(t)] if allow is not None else
              [t for t in terms if df.get(t) and df[t] <= n / 2] or [t for t in terms if df.get(t)])  # scoped matches come first
    if not useful:
        return []
    idfs = {t: math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5)) for t in useful}
    uph = ",".join("?" * len(useful))
    scores: dict = {}
    sql = f"SELECT p.term, p.doc, p.tf, d.len, d.kind FROM postings p JOIN docs d ON d.id = p.doc WHERE p.term IN ({uph})"  # noqa: S608
    for term, doc, tf, ln, kind in db.execute(sql, useful):
        if kind not in kinds or allow is not None and kind == "card" and doc[5:] not in allow:
            continue
        scores[doc] = scores.get(doc, 0) + idfs[term] * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * ln / avg))  # BM25, k1=1.2 b=0.75
    return heapq.nlargest(k, ((s, d) for d, s in scores.items()))


def _top_search(db, query, k, kinds, allow):
    if "note" in kinds:
        sync_memory(db)
    limit = k * 5 if isinstance(allow, dict) else k
    cards = {}
    while True:
        candidates = search(db, query, limit, kinds, allow)
        hits = []
        for score, doc in candidates:
            if doc.startswith("card:") and isinstance(allow, dict):
                name = doc[5:]
                if name not in cards:
                    cards[name] = load(name)
                card = cards[name]
                identity = (card.get("forge") or "", card.get("project") or "", card.get("mr_ref") or "",
                            card.get("sha") or "", card.get("goal_source") or "", card.get("target_branch") or "",
                            card.get("id") or "", card.get("branch") or "", card.get("last_stage") or "")
                if identity != allow.get(name):
                    continue
            hits.append((score, doc))
        if not isinstance(allow, dict) or len(hits) >= k or len(candidates) < limit:
            return hits, cards
        limit *= 2


def top(query, k=5, kinds=("card", "note"), allow=None):
    """The K most relevant cards and memory notes: [{id, kind, name, score, text}], text one line each."""
    with index_write_lock():
        d = _dir()
        marker = d / ".index-dirty"
        if not (d / "index.sqlite").exists() and any(d.glob("*.json")):
            marker.write_text(uuid.uuid4().hex)  # survive a kill after schema creation but before rebuilding
        hits, cards = [], {}
        rebuild = False
        dirty = None
        try:
            with index() as db:
                dirty = marker.read_text() if marker.exists() else None
                rebuild = dirty is not None or not db.execute("SELECT 1 FROM docs WHERE kind = 'card' LIMIT 1").fetchone() and any(d.glob("*.json"))
                if not rebuild:
                    hits, cards = _top_search(db, query, k, kinds, allow)
        except sqlite3.DatabaseError:
            dirty = marker.read_text() if marker.exists() else None
            rebuild = True
        if rebuild:
            reindex()  # cards from before the index (or a deleted index): built once
            if dirty is not None and marker.exists() and marker.read_text() == dirty:
                marker.unlink()
            with index() as db:
                hits, cards = _top_search(db, query, k, kinds, allow)
    hits = [h for h in hits if h[0] >= FLOOR * hits[0][0]] if hits else []
    out = []
    for score, doc in hits:
        kind, name = doc.split(":", 1)
        if kind == "card":
            card = cards.get(name) or load(name)
            text = summary(card)
            display_name = card.get("display_name") or name.split("@id-")[0]
        else:
            body = note_text(MEMORY / name)
            desc = re.search(r"^description:\s*(.+)$", body, re.M)
            rest = re.sub(r"\A---.*?---\s*", "", body, flags=re.S)
            text = ((desc[1].strip("\"' ") + " — ") if desc else "") + " ".join(rest.split())
            text = text[:420]
        out.append({"id": doc, "kind": kind, "name": name, "score": round(score, 3), "text": text,
                    **({"display_name": display_name} if kind == "card" else {})})
    return out[:k]


def digest(text):
    return hashlib.sha1(text.encode()).hexdigest()[:12]


def situation_token(card):
    stage = (card.get("last_stage") or "").rsplit("/", 1)[0]
    return digest(json.dumps([card.get("forge"), card.get("project"), card.get("branch"), card.get("mr_ref"), card.get("target_branch"),
                              card.get("assignment_goal_source", card.get("goal_source")), stage, card.get("handoff_epoch")]))


def fork_token(card):
    """A verdict is bound to the observed CI and thread evidence as well as the assignment."""
    return digest(json.dumps([situation_token(card), card.get("situation_source")]))


# ---- unified stage-attempt tracking (Center, Basement, DWIM, Orchestrator)


def attempt_sig(row, sha=None):
    """Canonical situation key for a stage attempt (matches orchestrate.sig)."""
    step = (row.get("next") or {}).get("step") or ""
    if step == "freeform":
        return f"freeform:{digest(row.get('goal') or '')}"
    if step == "verified" and isinstance(v := (row.get("mr") or {}).get("verify"), dict) and v.get("phase") == "fix":
        step = "verified-fix"  # the builder's fix of a verdict, as orchestrate.sig keys it
    s = (row.get("mr") or {}).get("sha") if sha is None else sha
    return f"{step}@{s or ''}"


def died_on_quota(d, row, dispatches=None):
    """Whether dispatch d ended on its agent's usage limit, not on the work: a tick saw it and marked it (`quota`, set
    in orchestrate.phase_cards, so it holds after the reset), or the scan's handoff names its agent as out of tokens
    now and d is that agent's latest dispatch in `dispatches` (newest first; older runs failed on their own). Such a run
    proved nothing, so the stall guards don't count it."""
    if d.get("quota"):
        return True
    import harness  # noqa: PLC0415 - harness imports greenlight, which loads before this module's callers need it
    agent = harness.canonical(d.get("agent"))
    nxt = row.get("next") or {}
    quota = agent == nxt.get("quota_agent") if "quota_agent" in nxt else "out of tokens" in (nxt.get("action") or "")
    if not (agent and isinstance(agent, str) and quota
            and agent == harness.canonical((row.get("agent") or {}).get("type"))):
        return False
    return dispatches is None or next((x for x in dispatches if harness.canonical(x.get("agent")) == agent), None) is d


def is_verified_push(d):
    """True when dispatch record `d` was a push-only turn during step `verified`."""
    sig_s = str(d.get("sig") or "")
    return sig_s.startswith("verified-push@") or (sig_s.startswith("verified@") and d.get("role") == "push")


def is_verified_publish(d):
    """True when dispatch record `d` was a Full send `publish@` turn during step `verified`."""
    return d.get("step") == "verified" and str(d.get("sig") or "").startswith("publish@")


def _push_moved_on(d, kind, at, head, v, dispatches, same):
    """A `verified` push-only turn moved on once the PR head left it, a verifier ran on it, or a verdict landed there."""
    pr = at.split(":", 1)[1] if kind == "verified-push" and ":" in at else at
    if bool(pr and head) and not same(pr, head):
        return True
    if not pr:
        return False
    t = int(d.get("ts") or 0)
    seen = [int(ts or 0) for s, ts in [(v.get("sha"), v.get("ts")), *(v.get("checked") or [])] if same(pr, s)]
    verifies = [int(x.get("ts") or 0) for x in dispatches
                if x.get("role") != "push" and str(x.get("sig") or "").startswith("verified@")
                and same(pr, str(x.get("sig") or "").partition("@")[2])]
    return any(e > t for e in (*seen, *verifies))


def moved_on(d, row, dispatches=()):
    """A `verified` dispatch that moved the verify -> fix -> re-verify loop on, so it's no repeat: a verifier whose verdict was
    recorded after it was sent, with no other verifier sent to its commit between (the receipt, or its `checked` history, has a
    verdict there; with none left, after a `reset` or on a receipt older than `checked`, a fix for that commit stands in for it),
    a push-only turn whose commit landed or was followed by verification, or a fixer whose commit landed (the head moved off it).
    VERIFY_MAX_ROUNDS bounds that loop instead. Every other step keeps counting each dispatch."""
    kind, _, at = str(d.get("sig") or "").partition("@")
    mr = row["mr"] if isinstance(row.get("mr"), dict) else {}
    head = mr["sha"] if isinstance(mr.get("sha"), str) else ""
    v = mr["verify"] if isinstance(mr.get("verify"), dict) else {}
    same = lambda a, b: bool(a and b) and (a.startswith(b) or b.startswith(a))  # noqa: E731 - a short sha names its commit too
    if kind == "verified-fix":
        return bool(at and head) and not same(at, head)
    if is_verified_push(d):
        return _push_moved_on(d, kind, at, head, v, dispatches, same)
    if kind == "publish":  # publish@<local head>:<PR sha>:<target>: it landed once the PR is off the sha it saw
        pr = at.split(":")[1] if at.count(":") >= 1 else ""
        return bool(pr and head) and not same(pr, head)
    if kind == "verified" and at:
        t = int(d.get("ts") or 0)  # a verdict or fix stamped before this dispatch, or in its second, says nothing about it (a re-send that recorded nothing)
        stamps = lambda sig: [int(x.get("ts") or 0) for x in dispatches  # noqa: E731
                              if x.get("sig") == sig and not (sig.startswith("verified@") and x.get("role") == "push")]
        seen = [int(ts or 0) for s, ts in [(v.get("sha"), v.get("ts")), *(v.get("checked") or [])] if same(at, s)]  # the receipt + the ones it replaced
        # a verdict at the commit answers (a fix sent off an older one excuses nothing); with none left, a fixer there stands in for it.
        # Each credits one verifier, the newest sent there before it: it can't tell which one recorded
        return any(e > t and not any(t < y < e for y in stamps(d.get("sig"))) for e in seen or stamps(f"verified-fix@{at}"))
    return False


def _local_work_checked(path: str, mr_sha: str) -> tuple[dict, bool]:
    """Single-fork fast path using `git status --porcelain=v2 --branch`. Returns `(local, confirmed)`."""
    out = git(path, "status", "--porcelain=v2", "--branch", "--untracked-files=normal")
    if out is None:
        return {}, False
    dirty, head, ab_ahead = 0, "", None
    for ln in out.splitlines():
        if ln.startswith("# branch.oid "):
            oid = ln[13:].strip()
            head = "" if oid == "(initial)" else oid
        elif ln.startswith("# branch.ab "):
            parts = ln[12:].split()
            if parts and parts[0].startswith("+") and parts[0][1:].isdigit():
                ab_ahead = int(parts[0][1:])
        elif ln and not ln.startswith("#"):
            dirty += 1
    ahead, confirmed = 0, bool(mr_sha and head)
    if mr_sha:
        if head and head != mr_sha:
            cnt = (git(path, "rev-list", "--count", f"{mr_sha}..HEAD") or "").strip()
            if cnt and cnt.isdigit():
                ahead = int(cnt)
            else:
                ahead = ab_ahead if ab_ahead is not None else 1
                confirmed = False
    elif ab_ahead is not None:
        ahead = ab_ahead
    return ({"dirty": dirty, "ahead": ahead} if (dirty or ahead) else {}), confirmed


def local_work(path, mr_sha=""):
    """Check whether a worktree has uncommitted files or unpushed local commits."""
    if not path:
        return {}
    return _local_work_checked(path, mr_sha or "")[0]


def local_summary(local):
    parts = []
    if d := local.get("dirty"):
        parts.append(f"{d} uncommitted file{'s' * (d != 1)}")
    if a := local.get("ahead"):
        parts.append(f"{a} unpushed commit{'s' * (a != 1)}")
    return ", ".join(parts)


def record_attempt(card_key, *, step, sig="", agent="agent", source="center", kind="", sha="", mr_iid=None,
                   subscription="default"):
    """Record a stage attempt in card['dispatches'] across all launch surfaces."""
    if not card_key or not step:
        return load(card_key) if card_key else blank("")
    entry = {
        "ts": int(time.time()),
        "agent": str(agent or "agent")[:40],
        "step": str(step),
        "sig": str(sig or f"{step}@{sha}"),
        "source": str(source or "center")[:24],
        "subscription": str(subscription or "default")[:40],
        "kind": str(kind or "")[:32],
        "sha": str(sha or "")[:40],
        "mr_iid": mr_iid,
        "pending": False,
    }
    # a fresh verifier's launch, or a build (orchestrate.last_builder): a builder fixing its verdict, a fix run beside
    # Verify, or your Diff notes' agent (dash.feedback)
    build = entry["sig"].startswith("verified-fix") or step == "verified" and (kind in BUILD_KINDS or source == "notes")
    if role := "verify" if kind == "verify" else "build" if build else "":
        entry["role"] = role
    with lock():
        c = load(card_key)
        kept = [d for d in c.get("dispatches") or []
                if d.get("pending") or ((d.get("step") == step or str(d.get("sig") or "").startswith(PUBLICATION))  # its limit spans steps
                                        and (mr_iid is None or d.get("mr_iid") in (None, mr_iid)))]
        c["dispatches"] = [entry] + kept
        label = kind or step.replace("_", " ")
        append_activity(c, started_line(label, entry["agent"], entry["source"], entry["subscription"]),
                        kind="attempt", step=step, sha=sha, agent=entry["agent"], role=role,
                        subscription=entry["subscription"])
        save(c)
        return c


def reset_attempts(card_key, *, step=None):
    """Clear completed stage attempts and forks on a workspace card."""
    with lock():
        c = load(card_key)
        if not step or (c.get("fs_recovery") or {}).get("step") == step:
            c.pop("fs_recovery", None)
        c["dispatches"] = [d for d in c.get("dispatches") or []
                           if d.get("pending") or (step and d.get("step") != step)]
        if step:
            c["forks"] = {k: v for k, v in (c.get("forks") or {}).items()
                          if not k.startswith((f"{step}@", f"{step}-fix@", f"{step}-push@")) and k != step}
        else:
            c["forks"] = {}
        append_activity(c, f"Reset stage attempts{f' for {step}' if step else ''}", kind="attempt", step=step or "")
        save(c)
        return c


def _matching_attempts(card, step, mr_iid, cur_sig):
    out = []
    for d in card.get("dispatches") or []:
        if d.get("pending") or d.get("agent") == "launch pending":
            continue
        if d.get("step") != step or str(d.get("sig") or "").startswith("rereview@"):
            continue
        if mr_iid is not None and d.get("mr_iid") not in (None, mr_iid):
            continue
        if step == "freeform" and d.get("sig") and d.get("sig") != cur_sig:
            continue
        out.append(d)
    return out


def _attempt_reason(count, same_sha, local):
    if local:
        return f"Tried {count}× · {local_summary(local)}"
    if same_sha >= 1:
        return "Failed on this commit" if same_sha == 1 else f"Failed {same_sha}× on this commit"
    return f"Failed {count}× on this step"


_CONCURRENT_ABORT_RE = re.compile(
    r"\b(?:another|other|existing|active|sibling|concurrent)\s+(?:agent|session|pane|worker)\b"
    r".*\b(?:running|working|active|in progress|already|handling)\b"
    r"|\b(?:aborting|stopping|exiting|stepping aside|not making changes|skipping|standing down)\b"
    r".*\b(?:another|other|concurrent|already running|sibling)\s+(?:agent|session|pane|worker)\b",
    re.I,
)


def _is_concurrent_abort(d, row, card, matching):
    """True when dispatch `d` was a concurrent-launch self-abort rather than a genuine stage failure."""
    if d.get("concurrent_abort") or d.get("aborted"):
        return True
    if not matching or d is not matching[0]:
        return False
    texts = [
        (row.get("agent") or {}).get("last") or "",
        card.get("current_hypothesis") or "",
    ]
    return any(_CONCURRENT_ABORT_RE.search(str(t)) for t in texts if t)


def _worktree_pane_activity(row, live_agents=None):
    """Return (any_working, any_active) across the row's agent and any live sibling panes in the worktree."""
    ag = row.get("agent") or {}
    ag_state = ag.get("state") or "none"
    panes = list(live_agents) if live_agents is not None else list(row.get("agents") or ())
    any_working = (
        ag_state == "working"
        or bool(ag.get("settling"))
        or bool(ag.get("any_active"))
        or int(ag.get("active_panes") or 0) > 0
        or any(isinstance(p, dict) and (p.get("state") == "working" or p.get("settling")) for p in panes)
    )
    any_active = (
        any_working
        or ag_state == "waiting"
        or any(isinstance(p, dict) and p.get("state") == "waiting" for p in panes)
    )
    return any_working, any_active


def _is_resolved_push_attempt(d, local):
    """True when a failed push attempt at step `verified` is confirmed cleared by local git inspection."""
    if is_verified_push(d):
        return not local.get("ahead")
    if is_verified_publish(d):
        return not local.get("ahead") and not local.get("dirty")
    return False


def stage_attempts(card, row, *, check_local=False, local_cache=None, live_agents=None):
    """Completed attempts for row's current stage, and whether it is stuck (1 on same commit or 2 on same step)."""
    nxt = row.get("next") or {}
    step = nxt.get("step") or ""
    if not step or step in ("done", "parked", "plan"):
        return None
    mr = row["mr"] if isinstance(row.get("mr"), dict) else {}
    mr_iid, sha = mr.get("iid"), (raw_sha if isinstance(raw_sha := mr.get("sha"), str) else "")
    cur_sig = attempt_sig(row, sha)
    matching = _matching_attempts(card, step, mr_iid, cur_sig)
    any_working, any_active = _worktree_pane_activity(row, live_agents=live_agents)
    dispatches = card.get("dispatches") or []
    # Drop concurrent-launch self-aborts before dropping the in-flight dispatch so a self-aborted duplicate
    # never masks the still-running dispatch or counts as a failed stage attempt.
    non_aborted = [d for d in matching if not _is_concurrent_abort(d, row, card, matching)]
    # drop the running dispatch first: filtering first would make [1:] drop an older real failure instead
    failed = [d for d in (non_aborted[1:] if any_active else non_aborted) if not moved_on(d, row, dispatches)]
    if not failed:
        return None
    if check_local and row.get("path"):
        lkey = (row["path"], sha)
        has_push = any(is_verified_push(d) or is_verified_publish(d) for d in failed)
        cached = local_cache.get(lkey) if local_cache is not None else None
        if isinstance(cached, tuple) and len(cached) == 2:
            local, confirmed = cached
        elif isinstance(cached, dict) and not (has_push and not cached.get("ahead")):
            local, confirmed = cached, False
        else:
            local, confirmed = _local_work_checked(row["path"], sha or "")
            if local_cache is not None:
                local_cache[lkey] = (local, confirmed)
        if confirmed and has_push:
            failed = [d for d in failed if not _is_resolved_push_attempt(d, local)]
            if not failed:
                return None
    else:
        local = {}
    count = len(failed)
    here = [d.get("sig") == cur_sig or bool(sha and d.get("sha") == sha) for d in failed]
    same_sha = sum(here)
    counted_here = [h for d, h in zip(failed, here, strict=True) if not died_on_quota(d, row, dispatches)]  # listed, but a quota death never makes it stuck
    stuck = False if any_working else bool(any(counted_here) or len(counted_here) >= 2)
    nxt_agent = nxt.get("agent")
    if stuck and count == 1 and "out of tokens" in (nxt.get("action") or "") and nxt_agent and nxt_agent not in {d.get("agent") for d in failed}:
        stuck = False
    last = failed[0]
    summary_text = ((card.get("failed_approaches") or [""])[0] or card.get("current_hypothesis") or (row.get("agent") or {}).get("last") or "")
    summary_text = " ".join(str(summary_text).split())[:160]
    return {
        "count": count,
        "same_sha": same_sha,
        "stuck": stuck,
        "step": step,
        "last": {"ts": int(last.get("ts") or 0), "agent": last.get("agent") or "", "source": last.get("source") or "", "kind": last.get("kind") or ""},
        "reason": _attempt_reason(count, same_sha, local),
        "summary": summary_text,
        **({"local": local} if local else {}),
    }


def retry_context(card, attempts):
    """Short addendum appended to retry prompts so the next agent does not repeat a failed approach."""
    if not attempts or attempts.get("count", 0) < 1:
        return ""
    last = attempts.get("last") or {}
    who = last.get("agent") or "a previous agent"
    lines = [f"Prior attempt failed on this stage ({attempts.get('reason') or 'previous attempt did not advance it'}; last: {who}). "
             "Do not repeat the same approach — diagnose why the earlier attempt failed before editing."]
    lines.extend(f"- Prior failed approach: {fa[:220]}" for fa in (card.get("failed_approaches") or [])[:2])
    if not (card.get("failed_approaches")) and attempts.get("summary"):
        lines.append(f"- Last agent note: {attempts['summary'][:220]}")
    if local := attempts.get("local"):
        lines.append(f"- Local worktree already has {local_summary(local)}: inspect existing local changes before starting over.")
    return "\n".join(lines)[:800]


# ---- CLI


def current_key(name):
    """A manual show/brief by display name follows the current scan, not a replaced worktree's old card."""
    try:
        rows = json.loads((_state() / "last.json").read_text())["rows"]
    except (OSError, ValueError, KeyError, TypeError):
        return name
    matches = [r for r in keyed(_named(rows), migrate=False) if r["name"] == name]
    if len(matches) > 1:
        raise SystemExit(f"{name!r} is ambiguous; use the exact card key from a dispatch brief")
    return matches[0]["card"] if matches else name


def _prefetch_touch(row):
    touch_prior = load(row.get("card") or row["name"])
    same_scope = (
        touch_prior.get("forge") == row.get("forge") and touch_prior.get("project") == row.get("project")
        and touch_prior.get("mr_ref") == (row.get("mr") or {}).get("ref", "")
        and touch_prior.get("branch") == row.get("branch")
        and touch_prior.get("target_branch") == (row.get("mr") or {}).get("target_branch")
    )
    return touched(
        row, touch_prior["touched_files"] if same_scope else [],
        touch_prior.get("touched_dirty", []) if same_scope else [],
        touch_prior.get("touched_committed") if same_scope else [], with_dirty=True,
    )


def observe_all(scan=None):
    """Refresh from live facts so an old last.json cannot undo a generated goal."""
    if scan is None:
        import greenlight
        scan = greenlight.scan
    rows = keyed(scan(save=True)["rows"])
    recs = decision_records()
    pre_touches: list = [_UNSET] * len(rows)
    if len(rows) > 1:
        from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415
        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
            pre_touches = list(pool.map(_prefetch_touch, rows))
    moves = []
    for r, pt in zip(rows, pre_touches):
        _, moved = observe(r, contract(r), recs=recs, _precomputed_touch=pt)
        if moved:
            moves.append((r["name"], moved))
    return moves


def _print_steward_log(key, c, as_json):
    entries = activity_of(c, limit=50)
    if as_json:
        print(json.dumps({"ws": key, "steward": bool(c.get("steward")), "drift": c.get("steward_drift"), "activity": entries}, indent=1))
        return
    for e in entries:
        ts = time.strftime("%m-%d %H:%M", time.localtime(e.get("ts") or 0))
        print(f"{ts} {'ok' if e.get('ok', True) else 'ERR'} {e.get('summary', '')}" + (f" — {e['detail']}" if e.get("detail") else ""))
    if not entries:
        print("(no activity)")


def _ping_for_card(ping_key, prefix, card_key):
    """Exact card match for `@<prefix>:<card_key>:<suffix>` (no prefix collision with `card_key:sub`)."""
    return ping_key.startswith(f"@{prefix}:") and ping_key.rpartition(":")[0] == f"@{prefix}:{card_key}"


def _ping_ts(raw):
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, dict):
        ts = raw.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            return float(ts)
    return None


def _all_older_than(raw_values, started):
    """True only when at least one valid positive timestamp is present and none is malformed or >= started."""
    saw_valid = False
    for raw in raw_values:
        if raw is None:
            continue
        ts = _ping_ts(raw)
        if ts is None or ts <= 0 or ts >= started:
            return False
        saw_valid = True
    return saw_valid


def _resolve_orphan_drift_pings(op, key, card, open_pings, started, greenlight):
    import decisions

    last_pk = (card.get("steward_confirmed_prev") or {}).get("ping_key")
    if last_pk:
        candidates = [last_pk] if last_pk in open_pings else []
    else:
        candidates = [k for k in open_pings if _ping_for_card(k, "drift", key)]
    if not candidates:
        return
    candidate_set = set(candidates)
    open_by_key = {
        r.get("key"): r
        for r in decisions.load()
        if decisions.is_open(r) and r.get("key") in candidate_set
    }
    for pk in dict.fromkeys(candidates):
        if load(key).get("steward_drift"):
            return
        raw_ping = open_pings.get(pk) if isinstance(open_pings, dict) else None
        rec = open_by_key.get(pk)
        if rec is not None:
            if _all_older_than((rec.get("last_ts"), rec.get("ts"), raw_ping), started):
                greenlight.resolve(pk, f"steward {op}", only=rec)
        elif _all_older_than((raw_ping,), started):
            greenlight.release_closed_key(pk)


def resolve_steward_pings(op, key, card, ping_key, started):
    """Resolve open steward drift/rereview pings without closing concurrently published replacements."""
    with contextlib.suppress(Exception):
        import greenlight

        open_pings = greenlight.pinged()
        if ping_key and ping_key in open_pings:
            greenlight.resolve(ping_key, f"steward {op}")
        elif op == "confirm" and ping_key is None and not load(key).get("steward_drift"):
            _resolve_orphan_drift_pings(op, key, card, open_pings, started, greenlight)
        if op == "off":
            for pk in dict.fromkeys(k for k in open_pings if _ping_for_card(k, "rereview", key)):
                greenlight.resolve(pk, f"steward {op}")


def _cli_steward(args, opt):
    """CLI handler: ws_state.py steward <ws|#N|!N> on|off|confirm|status|log [--project P] [--json]."""
    if len(args) < 3 or args[2] not in ("on", "off", "confirm", "status", "log"):
        sys.exit("usage: ws_state.py steward <ws|#N|!N> on|off|confirm|status|log [--project P] [--json]")
    key, row = resolve_card_key(args[1], project=opt("--project"))
    op, as_json = args[2], "--json" in args
    if op in ("on", "confirm"):  # it merges by itself from here on
        phone_origin.refuse()
    started = int(time.time())
    c, ping_key = (set_steward(key, op == "on", row=row) if op in ("on", "off")
                   else confirm_drift(key) if op == "confirm" else (load(key), None))
    if ping_key or op in ("off", "confirm"):
        resolve_steward_pings(op, key, c, ping_key, started)
    if op == "log":
        return _print_steward_log(key, c, as_json)
    if as_json:
        print(json.dumps({"ws": key, "steward": bool(c.get("steward")), "head": c.get("steward_head", ""),
                          "target": c.get("steward_target", ""), "drift": c.get("steward_drift"),
                          "activity": activity_of(c, limit=10)}, indent=1))
    else:
        drift = f" [drift: {c['steward_drift']['kind']}]" if c.get("steward_drift") else ""
        print(f"{key}: steward={'on' if c.get('steward') else 'off'}{drift}")


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "help"
    opt = lambda k: args[args.index(k) + 1] if k in args and args.index(k) + 1 < len(args) else None
    many = lambda k: [args[i + 1] for i, a in enumerate(args[:-1]) if a == k]
    if cmd == "show" and len(args) > 1:
        c = load(args[1] if "--exact" in args else current_key(args[1]))
        print(json.dumps(c, indent=1) if "--json" in args else brief(c))
    elif cmd == "brief" and len(args) > 1:
        print(brief(load(args[1] if "--exact" in args else current_key(args[1]))))
    elif cmd == "set" and len(args) > 1:
        c = update(args[1] if "--exact" in args else current_key(args[1]),
                   hypothesis=opt("--hypothesis"), decision=many("--decision"), failed=many("--failed"),
                   risk=many("--risk"), clear_risks="--clear-risks" in args, if_situation=opt("--if-situation"))
        print(brief(c))
    elif cmd == "steward":
        _cli_steward(args, opt)
    elif cmd == "top" and len(args) > 1:
        k = int(opt("-k") or 5)
        q = " ".join(a for i, a in enumerate(args[1:], 1) if a not in ("-k", "--json") and args[i - 1] != "-k")
        hits = top(q, k)
        print(json.dumps(hits, indent=1) if "--json" in args else "\n".join(f"{h['score']:6.2f} {h['kind']} {h['name']}: {h['text']}" for h in hits))
    elif cmd == "observe":
        for name, moved in observe_all():
            print(f"{name}: {moved[0] or '(new)'} → {moved[1]}")
    elif cmd == "reindex":
        with index_write_lock():
            marker = _dir() / ".index-dirty"
            token = uuid.uuid4().hex
            marker.write_text(token)
            count = reindex()
            if marker.exists() and marker.read_text() == token:
                marker.unlink()
        print(f"indexed {count} docs")
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    diag.check_state()
    main()
