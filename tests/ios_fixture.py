"""Runs the iPhone app's tests (ios/) in a simulator against a real phone server with a throwaway GREENLIGHT_HOME.

    python3 tests/ios_fixture.py [--keep] [--shots DIR] [--only GreenlightUITests/PairAndAnswer/testX] [--device NAME]

The tests drive each host through a control server on 127.0.0.1, whose address they get in GL_CONTROL (and GL_CONTROL2 for a second
isolated host): `Control` below, one method per path. It has no part in the product. `--keep` leaves the simulator and its build for
the next run; without it both are deleted, also when this run is stopped or killed (`_run_janitor`)."""
import argparse
import contextlib
import http.server
import json
import os
import select
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import ClassVar

ROOT = Path(__file__).resolve().parent.parent
OWNED_MARKER = ".gl-ios-fixture-owned"
SUITE_SECS = 12600  # the ~122 UI tests need headroom on a small Mac; .greenlight-tryout.json gives the gate 5 minutes more
SHOW_SECS = (15, 30)  # how long a screen may take: normally, and at most. The phone waits 40 for more of a reply, so one that needed a second ask still fails
EACH_TEST_SECS = 1200  # for one stuck test; the slowest that ever passed on an overloaded Mac took 848

ACTS = [{"id": "tell", "label": "Retry it", "say": "Run the job again.", "does": "The agent runs the same job once more"},
        {"id": "leave", "label": "Leave it", "say": "", "does": "Nothing happens"}]
ASKS = {
    "job": ("agent-stuck", "The nightly job failed twice. Run it again?", ACTS),
    "long": ("agent-stuck", "The import finished with 14 rows it couldn't read. Keep the rows it did read, or throw the import away and start again?",
             [{**ACTS[0], "label": "Keep the rows it could read and list the others"}, {**ACTS[1], "label": "Throw it away and start again"}]),
    "merge": ("merge", "Merge the search index rewrite?", [{"id": "merge", "label": "Merge it", "say": "", "does": "Merges the pull request"}]),
    "part": ("agent-stuck", "The release notes are ready. What next?", [*ACTS, {"id": "tell", "label": "Merge it", "say": "Merge it.", "does": "Merges the pull request"}]),
}


def pucks(now):
    """Workspaces as the board has them: one of each kind of goal, one merged, and one decision of Chief's."""
    def puck(name, goal, state="working", step="reviewed", at=3, agent="working", drive=True, do="Your agent is working on it now.", by="your agent", **more):
        return {"name": name, "path": f"/work/{name}", "owner": "working", "project": "shop", "goal": goal, "state": state, "step": step, "steps": ["s"] * 9, "step_index": at, "full_send": drive,
                "agent": {"state": agent}, "activity": [{"ts": now - 600 * at, "kind": "note"}],
                "mr": {"ref": f"#{20 + at}", "web_url": f"https://example.com/{20 + at}", "state": "opened"} if at > 2 else {},
                "life": {"stage": "build" if at < 3 else "review", "sub_name": "Implement" if at < 3 else "First review", "do": do, "holder": by}, **more}
    chose = {"ts": now - 7200, "kind": "decided", "ok": True, "summary": "Chief kept the old address book format", "detail": "Two other apps still read it, and changing it later is easy."}
    def on(at, source, target):  # its PR, on the branch it's stacked on
        return {"mr": {"ref": f"#{20 + at}", "web_url": f"https://example.com/{20 + at}", "state": "opened", "source_branch": source, "target_branch": target}}
    return [puck("sign-in", "Remember who signed in", state="needs", agent="waiting", action="Answer its agent", activity=[chose], **on(3, "sign-in", "main")),
            puck("sign-in-form", "Load the sign-in form at once", step="verified", at=4, **on(4, "sign-in-form", "sign-in")),
            puck("search", "Search finds words with typos in them, in every language the shop sells in", step="ci_green", at=5),
            puck("receipts", "Print receipts on the new paper", state="crashed", at=2, do="Its agent stopped. Greenlight starts it again.", by="Greenlight"),
            puck("import", "Import last year's orders", state="raised", at=8, action="Read the result and approve it", do="It is built and checked. Read the result, then approve it on your Mac.", by="you"),
            puck("notes", "Tidy the release notes", state="quiet", agent="idle", drive=False, step="threads", at=1, do="Two comments are waiting for a reply.", by="reviewers"),
            puck("docs", "Explain refunds in the help pages", state="done", mr={"state": "merged", "ref": "#7"},
                 activity=[{"ts": now - 60, "kind": "merge", "ok": True}])]


def runway_board(now):
    """A full Runway board: tracks across all five stages, step moves, a sent-back change, a parked change, and merged proof."""
    steps = ["mr_open", "reviewed", "ci_green", "no_conflicts", "verified", "merge"]

    def track(name, goal, step, idx, pr, state="working", **more):
        return {
            "name": name, "path": f"/work/{name}", "owner": "working", "project": "shop", "goal": goal,
            "state": state, "step": step, "steps": list(steps), "step_index": idx,
            "full_send": True, "full_send_since": now - 7200, "agent": {"state": "working"},
            "mr": {"iid": pr, "ref": f"#{pr}", "web_url": f"https://example.com/{pr}", "state": "opened", "title": goal},
            "activity": [], **more,
        }

    pucks_list = [
        track("sign-in", "Remember who signed in", "mr_open", 0, 50, state="needs", agent={"state": "waiting"}, action="Answer its agent"),
        track("sent-back", "Fix flaky retry queue", "reviewed", 1, 41, activity=[
            {"kind": "stage", "ts": now - 120, "summary": "verified/agent → reviewed/agent"},
            {"kind": "stage", "ts": now - 100000, "summary": "mr_open/agent → verified/agent"},
        ]),
        track("search", "Search finds words with typos", "ci_green", 2, 35, activity=[
            {"kind": "stage", "ts": now - 180, "summary": "reviewed/agent → ci_green/ci"},
            {"kind": "stage", "ts": now - 1800, "summary": "(new) → reviewed/agent"},
        ]),
        track("parked-ws", "Tidy billing emails", "ci_green", 2, 22, state="quiet", hidden=True),
        track("ready-ws", "Import last year's orders", "merge", 5, 19, state="raised", action="Read the result and approve it"),
    ]
    all_full = {k: {"state": "full", "note": "checked"} for k in ("goal", "bugs", "reliability", "security", "speed", "design", "clean_code")}
    part_proof = {**all_full, "security": {"state": "none", "note": ""}, "speed": {"state": "part", "note": "partial"}}
    merged_list = [
        {"name": "webhooks", "path": "/work/webhooks", "project": "shop", "state": "done",
         "mr": {"iid": 91, "ref": "#91", "state": "merged", "title": "Ship payment webhooks", "merged_at": "2026-12-28T10:30:00Z",
                "verify": {"phase": "pass", "quality": part_proof}}},
        {"name": "refunds", "path": "/work/refunds", "project": "shop", "state": "done",
         "mr": {"iid": 90, "ref": "#90", "state": "merged", "title": "Explain refunds in the help pages", "merged_at": "2026-12-28T09:00:00Z",
                "verify": {"phase": "pass", "quality": all_full}}},
        {"name": "notes-m", "path": "/work/notes-m", "project": "shop", "state": "done",
         "mr": {"iid": 88, "ref": "#88", "state": "merged", "title": "Update changelog wording", "merged_at": "2026-12-27T18:00:00Z"}},
    ]
    return {"pucks": pucks_list, "merged": merged_list, "scanned": 1}


def runway_many_board(now):
    """Runway board with 55 merged changes to exercise both the 10-row default and 50-row search pagination limits."""
    merged_list = [
        {"name": f"m-{i}", "path": f"/work/m-{i}", "project": "shop", "state": "done",
         "mr": {"iid": 200 + i, "ref": f"#{200 + i}", "state": "merged", "title": f"Batch merge item {i:02d}"},
         "activity": [{"kind": "merge", "ts": now - (56 - i) * 3600, "ok": True}]}
        for i in range(1, 56)
    ]
    return {"pucks": [], "merged": merged_list, "scanned": 1}


def projects_board(now, side="a"):
    """Multi-project boards across hosts (and an older-host variant carrying no project) for project-filter UI tests."""
    steps = ["mr_open", "reviewed", "ci_green", "no_conflicts", "verified", "merge"]

    def item(name, project, goal, step, idx, pr, state="working", **more):
        return {
            "name": name, "path": f"/work/{side}-{name}", "owner": "working", "project": project, "repo": "",
            "goal": goal, "state": state, "step": step, "steps": list(steps), "step_index": idx,
            "full_send": True, "full_send_since": now - 7200, "agent": {"state": "working"},
            "mr": {"iid": pr, "ref": f"#{pr}", "web_url": f"https://example.com/{pr}", "state": "opened", "title": goal},
            "activity": [], **more,
        }

    if side == "b":
        return {
            "pucks": [
                item("docs-guide", "acme/docs", "Write API migration guide", "reviewed", 1, 71),
            ],
            "merged": [
                {"name": "docs-faq", "path": "/work/b-docs-faq", "project": "acme/docs", "repo": "", "state": "done",
                 "mr": {"iid": 70, "ref": "#70", "state": "merged", "title": "Update onboarding FAQ", "merged_at": "2026-12-28T11:00:00Z"}},
            ],
            "scanned": 1,
        }
    if side == "old":
        return {
            "pucks": [
                item("legacy-fix", "", "Legacy host fix", "ci_green", 2, 81),
            ],
            "merged": [],
            "scanned": 1,
        }
    chose_shop = {"ts": now - 3600, "kind": "decided", "ok": True, "summary": "Chief kept shop checkout flow", "detail": "Lower risk."}
    chose_bill = {"ts": now - 1800, "kind": "decided", "ok": True, "summary": "Chief kept billing retries", "detail": "Avoids duplicates."}
    return {
        "pucks": [
            item("shop-cart", "acme/shop", "Speed up shop checkout", "ci_green", 2, 61, activity=[chose_shop]),
            item("bill-tax", "acme/billing", "Fix billing tax rounding", "reviewed", 1, 62, state="raised", action="Review tax rules", activity=[chose_bill]),
            {"name": "shop-done", "path": "/work/a-shop-done", "project": "acme/shop", "repo": "", "goal": "Ship shop coupons",
             "state": "done", "full_send": True, "mr": {"iid": 60, "ref": "#60", "state": "merged", "title": "Ship shop coupons"},
             "activity": [{"kind": "merge", "ts": now - 300, "ok": True}]},
        ],
        "merged": [
            {"name": "shop-done", "path": "/work/a-shop-done", "project": "acme/shop", "repo": "", "state": "done",
             "mr": {"iid": 60, "ref": "#60", "state": "merged", "title": "Ship shop coupons", "merged_at": "2026-12-28T10:30:00Z"}},
            {"name": "bill-done", "path": "/work/a-bill-done", "project": "acme/billing", "repo": "", "state": "done",
             "mr": {"iid": 59, "ref": "#59", "state": "merged", "title": "Ship billing exports", "merged_at": "2026-12-28T09:00:00Z"}},
        ],
        "scanned": 1,
    }


RULE = "─" * 60


def picker(question):
    return [RULE, " ☐ Storage", "", question, "", "❯ 1. The database", "     Slower, never out of date", "  2. Memory", "     Fast, empty after a restart",
            "  3. Type something.", RULE, "  4. Chat about this", "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]


PERMISSION = [RULE, " Bash command", "", "   npm test", "   Runs the tests", "", " Do you want to proceed?", " ❯ 1. Yes", "   2. Yes, and don't ask again for this command",
              "   3. No, and tell Claude what to do differently (esc)", ""]
WORKING = ["⏺ Ran 214 tests", "  ⎿  214 passed", "", "✻ Building… (esc to interrupt)"]


def _make_owned_home(root: Path, name: str) -> Path:
    """Create a fixture-owned throwaway home directory marked so reset/cleanup can never wipe an unowned path."""
    home = root / name
    home.mkdir(parents=True, exist_ok=True)
    (home / OWNED_MARKER).write_text("1", encoding="utf-8")
    return home


def _assert_owned(home: Path) -> None:
    if not (home / OWNED_MARKER).is_file():
        raise RuntimeError(f"refusing to wipe unowned GREENLIGHT_HOME: {home}")


def _load_backend(home: Path, host_label: str):
    """Bind GREENLIGHT_HOME to an owned tempdir before importing greenlight scripts."""
    _assert_owned(home)
    os.environ["GREENLIGHT_HOME"] = str(home)
    if str(ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(ROOT / "scripts"))
    import auto  # noqa: PLC0415
    import decisions  # noqa: PLC0415
    import microtick  # noqa: PLC0415
    import phone_api  # noqa: PLC0415

    microtick.orchestrator_enabled = lambda *_, **__: True
    microtick.queue = auto.drain_microticks = lambda *_, **__: None  # nothing here carries an answer out
    phone_api.host_name = lambda: host_label
    return decisions, phone_api


def waiting(phone_api) -> list[str]:
    """The phones that brought a code and that nobody has allowed yet."""
    with phone_api._devices() as doc:
        return [d["id"] for d in doc["devices"] if d.get("pending")]


def _make_handler(phone_api):
    class Handler(phone_api.Handler):
        """The real one, except `cut` drops an answer's or a message's reply, `delay` slows one request, `fail` returns one 503, and a click on Allow
        lands before the phone hears that it paired."""
        cut = False
        cut_next = False
        fail_tell = None
        delay_path = ""
        delay_secs = 0.0
        hold_event: ClassVar[threading.Event | None] = None
        hold_armed = False
        hold_once = False
        hold_path = ""
        hold_lock: ClassVar[threading.Lock] = threading.Lock()
        holding: ClassVar[set[int]] = set()
        fail_path = ""
        blind = False
        refuse = False
        slow_until = 0.0
        late_path = ""
        parked: ClassVar[set[int]] = set()  # the threads whose answer `late` holds

        def parse_request(self):
            """A host that is down answers nothing, on a connection it already had either."""
            up = self.server.fileno() != -1 and not self.server.stopped.is_set()
            if not up:
                self.close_connection = True
            ok = up and super().parse_request()
            wait_ev = None
            tid = threading.get_ident()
            if ok:
                with Handler.hold_lock:
                    if Handler.hold_event is not None and Handler.hold_armed and (not Handler.hold_path or Handler.hold_path in self.path):
                        wait_ev = Handler.hold_event
                        Handler.holding.add(tid)
                        if Handler.hold_once:
                            Handler.hold_armed = False
            if wait_ev is not None:
                try:
                    wait_ev.wait(60.0)
                finally:
                    with Handler.hold_lock:
                        Handler.holding.discard(tid)
                if self.server.fileno() == -1 or self.server.stopped.is_set():
                    self.close_connection = True
                    return False
            if ok and Handler.delay_secs > 0 and (not Handler.delay_path or Handler.delay_path in self.path):
                wait = Handler.delay_secs
                Handler.delay_secs, Handler.delay_path = 0.0, ""
                time.sleep(wait)
            return ok

        def do_GET(self):  # noqa: N802
            if Handler.fail_path and Handler.fail_path in self.path:
                Handler.fail_path = ""
                self._reply(503, {"error": "down"})
                return
            if self.path.split("?", 1)[0] == "/v1/chief":
                time.sleep(max(0.0, Handler.slow_until - time.time()))
            super().do_GET()

        def do_POST(self):  # noqa: N802
            if Handler.fail_tell and self.path.endswith(("/tell", "/send")):
                fail, Handler.fail_tell = Handler.fail_tell, None
                fail()
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._reply(500, {"error": "internal", "why": "Something went wrong on that host."})
                return
            if Handler.refuse and self.path.endswith("/send"):
                Handler.refuse, Handler.slow_until = False, time.time() + 6
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self._reply(503, {"did": "failed", "why": "Chief couldn't be started on the host."})
                return
            super().do_POST()

        def _reply(self, code, obj, etag=""):
            base = self.path.split("?", 1)[0]
            if Handler.blind and self.command == "GET" and base == "/v1/chief":
                raise ConnectionResetError
            # A cached questions list is fresh only after the host replies, including a 304.
            page = self.command == "GET" and (code == 200 or (code == 304 and base == "/v1/questions"))
            failed_send = self.command == "POST" and base == "/v1/chief/send" and code == 500
            if Handler.late_path and Handler.late_path in (self.path, base) and (page or failed_send):
                Handler.parked.add(threading.get_ident())
                try:
                    while Handler.late_path in (self.path, base):
                        time.sleep(0.02)
                finally:
                    Handler.parked.discard(threading.get_ident())
            if Handler.cut_next and self.command == "GET" and base == "/v1/chief":
                Handler.cut_next = False
                raise ConnectionResetError
            if Handler.cut and self.command == "POST" and self.path.endswith(("/answer", "/tell", "/send", "/decide")):
                cut_mode, Handler.cut = Handler.cut, False
                Handler.cut_next = cut_mode == "twice"
                if cut_mode == "fail_center":
                    Handler.fail_path = "/v1/center/"
                raise ConnectionResetError
            if self.path == "/v1/pair" and code == 200 and self.server.confirm:
                end = time.monotonic() + 5
                while obj["device"] in waiting(phone_api):
                    if time.monotonic() > end:
                        raise RuntimeError("nobody clicked Allow")
                    time.sleep(0.01)
            super()._reply(code, obj, etag)

    return Handler


class Control:
    """One host, as a test moves it."""
    def __init__(self, home: Path, decisions_mod, phone_api_mod):
        _assert_owned(home)
        self.home, self.claude = home, home.parent / f"{home.name}-claude"  # the stand-in for the claude CLI, beside the home it works for
        self.claude.mkdir(exist_ok=True)
        self.decisions = decisions_mod
        self.phone_api = phone_api_mod
        self.handler_cls = _make_handler(phone_api_mod)
        self.srv, self.port, self.pushed, self.pucks, self.tail, self.typed = None, 0, [], "", WORKING, []
        import voice_standin  # noqa: PLC0415
        self.voice = voice_standin.Voice()
        self.began = int(time.time() - 720) * 1000
        self.somebody_here = True  # to click Allow
        self.start()

    def start(self, **_):
        if not self.srv:
            self.srv = self.phone_api.Server(self.port)
            self.srv.RequestHandlerClass = self.handler_cls
            self.srv.confirm = self._click_allow if self.somebody_here else None
            self.port = self.srv.server_address[1]
            threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()
            threading.Thread(target=self.phone_api._push, args=(self.srv,), daemon=True).start()
            threading.Thread(target=self.phone_api._relay, args=(self.srv,), daemon=True).start()

    def _click_allow(self, device, _name):
        """The person at the host, asked through the hook the Mac's dialog uses."""
        self.phone_api.allow(device)

    def _set_hold(self, enabled=False, path="", once=False):
        with self.handler_cls.hold_lock:
            prev = self.handler_cls.hold_event
            if prev is not None:
                prev.set()
            self.handler_cls.hold_event = threading.Event() if enabled else None
            self.handler_cls.hold_armed = enabled
            self.handler_cls.hold_once = enabled and once
            self.handler_cls.hold_path = path if enabled else ""

    def stop(self, **_):
        if self.srv:
            self.srv.stopped.set()
            self._set_hold(False)
            self.handler_cls.late_path = ""
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def reset(self, **_):
        """An empty host with no phones, and a pairing code."""
        _assert_owned(self.home)
        self.stop()
        self.quiet()
        self.pushed, self.pucks, self.tail, self.typed = [], "", WORKING, []
        sys.modules["phone_loft"]._last = (0, {})  # the last test's board
        self.handler_cls.cut = self.handler_cls.cut_next = False
        self.handler_cls.fail_tell = None
        self.somebody_here = True
        self.handler_cls.delay_secs = 0.0
        self._set_hold(False)
        self.handler_cls.blind = self.handler_cls.refuse = False
        self.handler_cls.slow_until = 0.0
        self.handler_cls.late_path = ""
        self.handler_cls.delay_path = ""
        self.handler_cls.fail_path = ""
        for f in self.home.iterdir():
            if f.name == OWNED_MARKER:
                continue
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        self.voice.reset()
        key = self.home / "live.key"
        key.touch(0o600)
        key.write_text("not-a-real-key", encoding="utf-8")
        (self.home / "config.json").write_text(json.dumps({"phone": {"enabled": True, "live": {"provider": "openai", "key": str(key)}}, "away": {"enabled": False}}), encoding="utf-8")
        now = int(time.time())
        (self.home / "last.json").write_text(json.dumps({"ts": now, "rows": []}), encoding="utf-8")  # Chief checks its questions against a board
        # Keep throwaway homes isolated from host ADE auto-import (orca/cmux/herdr/t3) on every Chief turn.
        (self.home / "repos.json").write_text("[]", encoding="utf-8")
        (self.home / "imported.json").write_text(json.dumps({"ts": now, "pending": []}), encoding="utf-8")
        self.start()
        return self.code()

    def quiet(self):
        """End what Chief is doing: it writes in the folder about to be emptied."""
        import chat_tabs  # noqa: PLC0415
        import phone_chief  # noqa: PLC0415
        self.go()
        with contextlib.suppress(OSError):  # a test that failed may have left it so
            self.unreadable(on="no")
        all_tabs = [t["id"] for t in chat_tabs.load()]
        for tid in all_tabs:
            phone_chief.stop(tab_id=tid)
        end = time.monotonic() + 10
        while time.monotonic() < end and any(phone_chief._alive(f.stem, tid) for tid in all_tabs for f in phone_chief.folder(tid).glob("turns/*.json")):
            time.sleep(0.05)
        for f in ("go", "heard"):
            (self.claude / f).unlink(missing_ok=True)

    def go(self, **_):
        """Let a reply told to "please wait" finish."""
        (self.claude / "go").touch()

    def say(self, words, **_):
        """Said in Live Chat, as the voice service hears it."""
        self.voice.say(words)

    def overhear(self, words, **_):
        """Heard in Live Chat, and not taken for something you asked."""
        self.voice.overhear(words)

    def gemini(self, **_):
        """The host's voice service is Gemini, not OpenAI."""
        f = self.home / "config.json"
        doc = json.loads(f.read_text(encoding="utf-8"))
        doc["phone"]["live"]["provider"] = "gemini"
        f.write_text(json.dumps(doc), encoding="utf-8")

    def hangup(self, **_):
        self.voice.hang_up()

    def novoice(self, how="refuses", **_):
        """The voice service "refuses" calls, is "down", or was taken out of the host's settings ("gone")."""
        self.voice.refuse, self.voice.down = how == "refuses", how == "down"
        if how == "gone":
            (self.home / "config.json").write_text(json.dumps({"phone": {"enabled": True}}), encoding="utf-8")

    def unsure(self, text, **_):
        """A message the host went down on as it started Chief."""
        import phone_chief  # noqa: PLC0415
        with phone_chief._thread() as doc:
            doc["messages"].append({"id": "x:unsure-1", "kind": "you", "text": text, "at": time.time(), "starting": True})

    def talked(self, **_):
        """A long conversation, had from another phone."""
        import phone_chief  # noqa: PLC0415
        with phone_chief._thread() as doc:
            for i in range(1, 13):
                turn = f"{i:032x}"
                reply = {"turn": turn, "rev": 1, "state": "done", "text": f"Reply {i} of 12.", "status": "", "steps": [], "options": [], "approvals": [],
                         "model": "", "accepted": False, "took": True}
                doc["messages"].append({"id": f"x:talked-{i}", "kind": "you", "text": f"Question {i} of 12", "at": time.time(), "turn": turn, "reply": reply})

    def limit(self, **_):
        """Chief turns down what's approved next: its approvals are gone."""
        import phone_chief  # noqa: PLC0415
        for f in phone_chief.folder().glob("approvals*.json"):
            f.write_text("{}", encoding="utf-8")

    def code(self, **_):
        return {"url": f"http://127.0.0.1:{self.port}", "code": self.phone_api.new_code()}

    def ask_first(self, **_):
        """Nobody is at the host: a new phone waits until `allow`. Until the next `reset`."""
        self.somebody_here = False
        if self.srv:
            self.srv.confirm = None

    def allow(self, **_):
        return {"allowed": [d for d in waiting(self.phone_api) if self.phone_api.allow(d)]}

    def board(self, name="", **_):
        """The host's workspaces: "busy", "opened" (one of those now has a PR), "quiet", "asking" (an agent waits, with no question sent) or none;
        "broken" can't be read."""
        self.pucks, self.set_at = name, time.time()  # one time for all its answers: a decision made at another time is another decision

    def snapshot(self):
        if self.pucks == "broken":
            raise OSError("the board can't be read")
        if self.pucks == "runway":
            return runway_board(self.set_at)
        if self.pucks == "runway_many":
            return runway_many_board(self.set_at)
        if self.pucks in ("projects", "projects_b", "projects_old"):
            return projects_board(self.set_at, {"projects": "a", "projects_b": "b", "projects_old": "old"}[self.pucks])
        shown = {"quiet": ("notes", "docs"), "asking": ("sign-in", "search")}
        ps = [p for p in pucks(self.set_at) if p["name"] in shown.get(self.pucks, [p["name"]])] if self.pucks else []
        if self.pucks == "opened":
            next(p for p in ps if p["name"] == "receipts").update(state="working", mr={"ref": "#30", "web_url": "https://example.com/30", "state": "opened"})
        return {"pucks": ps, "scanned": 1}

    def agent(self, asks="", **_):
        """What the sign-in workspace's agent is stopped on: "picker", "changed" (the same picker, now asking something else), "permission", or nothing."""
        self.tail = {"picker": picker("Where should sessions be kept?"), "changed": picker("Where should carts be kept?"), "permission": PERMISSION}.get(asks, WORKING)

    def orca(self, *args):
        """greenlight.orca, for the one terminal every workspace here has."""
        if args[:2] == ("terminal", "send"):
            self.typed.append(args[args.index("--text") + 1])
            self.tail = WORKING
        return {"terminal": {"tail": self.tail, "draft": ""}}

    def term(self, name, *_, wid=None, **__):
        if name == "import":
            return "no agent there"
        state = "waiting" if name == "sign-in" and self.tail is not WORKING else "working"
        return {"worktreeId": wid, "path": wid}, {"state": state, "agentType": "claude", "paneKey": "t:1", "stateStartedAt": self.began,
                                                  "lastAssistantMessage": ""}, "%1", self.orca("terminal", "read")["terminal"]

    def ask(self, name, mins="12", id="", workspace="", repo="", question="", **_):  # noqa: A002
        kind, default_question, acts = ASKS[name]
        qtext = question or default_question
        with self.decisions.book() as recs:
            rec = self.decisions.record(f"{qtext}\nOptions: {' | '.join(a['label'] for a in acts)}", "ping", f"@t:{name}:{id or len(recs)}", [], kind)
            qid = id or f"{len(recs) + 0xabc:x}-1"
            ts = rec["ts"] - 60 * int(mins)
            rec |= {"id": qid, "shown": [a["label"] for a in acts], "acts": acts, "ts": ts,
                    "attention": {"why": "blocking", "ts": ts, "stuck": [], "origin": qid}}
            if workspace:
                rec |= {"workspace": workspace, "proposal": {"tier": 2, "choice": acts[0]["label"], "agree": 8, "count": 9}}
            if repo:
                rec["repo"] = repo
            recs.append(rec)
        return {"id": rec["id"]}

    def change(self, id, **_):  # noqa: A002
        """The same question, now with other words."""
        with self.decisions.book() as recs:
            rec = next(r for r in recs if r["id"] == id)
            rec["question"] = rec["question"].replace("failed twice", "failed three times")

    def answer(self, id, text, **_):  # noqa: A002
        """An answer from the Mac app."""
        rec = next(r for r in self.decisions.load() if r["id"] == id)
        return self.decisions.deliver(f'{self.decisions.REPLY["notification"]}{rec["question"]}")\n{text}')

    def cut(self, times="once", **_):
        """The next answer is recorded and its reply lost; "twice": and so is the next look at Chief's conversation."""
        self.handler_cls.cut = times

    def refuse(self, **_):
        """Chief can't be started for the next message, and for 6 seconds after that its conversation is slow to come."""
        self.handler_cls.refuse = True

    def blind(self, on="yes", **_):
        """Looking at Chief's conversation fails, while messages still get through; or no longer does."""
        self.handler_cls.blind = on == "yes"

    def late(self, on="yes", path="/v1/chief", **_):
        """Hold a page or a simulated send failure until the test has checked the pending state."""
        self.handler_cls.late_path = path if on == "yes" else ""

    def unreadable(self, on="yes", **_):
        """Chief's conversation can't be read on the host, or can again."""
        (self.home / "chat-phone/thread.json").chmod(0 if on == "yes" else 0o600)

    def delay(self, secs="1.5", path="", **_):
        self.handler_cls.delay_secs = float(secs)
        self.handler_cls.delay_path = path

    def hold(self, on="yes", path="", once="no", **_):
        """Park matching requests until `hold(on='no')` releases them, avoiding fixed-second timing races."""
        self._set_hold(on == "yes", path=path, once=once == "yes")

    def fail(self, path="/v1/questions", **_):
        self.handler_cls.fail_path = path

    def fail_tell(self, asks="", **_):
        """The next message, to an agent or to Chief, gets an error and isn't taken. By then the agent asks something else."""
        self.handler_cls.fail_tell = lambda: self.agent(asks)

    def revoke(self, **_):
        for d in json.loads((self.home / "phone.json").read_text(encoding="utf-8"))["devices"]:
            self.phone_api.revoke(d["id"])

    def away(self, start="", **_):
        """The host's away hours, `start` first set as the Mac app would."""
        import away  # noqa: PLC0415
        return away.save(away.load() | {"start": int(start), "at": time.time()}) if start else away.load()

    def push(self, _cfg, _to, payload, *_):
        """phone_push.send, to the app in the simulator and not to Apple. `simctl push` starts no Notify extension, refuses a silent push
        and wakes the app only sometimes, so the app collects them (Push.swift). The extension itself needs a real phone."""
        self.pushed.append(payload)

    def collect(self, **_):
        out, self.pushed = self.pushed, []
        return {"pushes": out}

    def add_tab(self, title="", select="", **_):
        """Add a shared Chief chat tab on the host (as the Mac app or Chief would)."""
        import chat_tabs  # noqa: PLC0415
        return chat_tabs.add(title=title or None, select=select == "yes")

    def rename_tab(self, id, title, **_):  # noqa: A002
        """Rename a shared Chief chat tab on the host (as Chief would)."""
        import chat_tabs  # noqa: PLC0415
        return chat_tabs.rename(id, title)

    def select_tab(self, id, **_):  # noqa: A002
        """Select a shared Chief chat tab on the host (as Chief would)."""
        import chat_tabs  # noqa: PLC0415
        return chat_tabs.select(id)

    def reorder_tabs(self, order, **_):
        """Reorder shared Chief chat tabs on the host (as Mac or Chief would)."""
        import chat_tabs  # noqa: PLC0415
        ids = [s.strip() for s in order.split(",") if s.strip()] if isinstance(order, str) else list(order)
        return chat_tabs.reorder(ids)

    def fork_tab(self, id, title="", select="", **_):  # noqa: A002
        """Fork a shared Chief chat tab on the host (as Mac or Chief would)."""
        import chat_tabs  # noqa: PLC0415
        return chat_tabs.fork(id, title=title or None, select=select == "yes")

    def close_tab(self, id, **_):  # noqa: A002
        """Close a shared Chief chat tab on the host (as the Mac app or Chief would)."""
        import chat_tabs  # noqa: PLC0415
        return chat_tabs.close(id)

    def state(self, **_):
        """What the host recorded: each question's answer and whether a phone gave it, and the phones it knows, with how many take pushes."""
        f, heard, thread = self.home / "phone.json", self.claude / "heard", self.home / "chat-phone/thread.json"
        phones = json.loads(f.read_text(encoding="utf-8"))["devices"] if f.exists() else []
        with self.handler_cls.hold_lock:
            holding_n = len(self.handler_cls.holding)
        return {"answers": [f"{r['answer']}, {'phone' if r.get('device') else 'mac'}" for r in self.decisions.load() if r.get("answer")], "phones": len(phones), "typed": self.typed, "delaying": self.handler_cls.delay_secs > 0, "holding": holding_n, "parked": len(self.handler_cls.parked), "read": self.voice.read,
                "switches": self.voice.switches,
                "heard": len(heard.read_text(encoding="utf-8").splitlines()) if heard.exists() else 0,
                "sent": [m["text"] for m in json.loads(thread.read_text(encoding="utf-8"))["messages"]] if thread.exists() else [],  # also one stopped before Chief read it
                "pushes": sum(1 for d in phones if d.get("push"))}


def control_server(control):
    from _gl.quick_http import QuickHTTPServer  # noqa: PLC0415 - _load_backend put scripts/ on the path
    lock = threading.Lock()

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            pass

        def do_POST(self):  # noqa: N802
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            code = 200
            try:
                with lock:
                    out = getattr(control, self.path.strip("/"))(**args) or {}
            except Exception as e:  # noqa: BLE001 - the test that asked shows it
                code, out = 500, {"error": repr(e)}
            body = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = QuickHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_address[1]}"


def _run_host_worker(host_label: str, home: Path) -> int:
    """Serve one isolated phone host + control server in its own process until stdin closes."""
    decisions_mod, phone_api_mod = _load_backend(home, host_label)
    phone_api_mod.RELAY_SECS = 0.3
    ctrl = Control(home, decisions_mod, phone_api_mod)
    import chief_standin  # noqa: PLC0415
    import greenlight  # noqa: PLC0415
    import phone_center  # noqa: PLC0415
    import phone_live  # noqa: PLC0415
    import phone_loft  # noqa: PLC0415
    import phone_push  # noqa: PLC0415
    from dash_rpc import pane_ask  # noqa: PLC0415
    os.environ |= {"PATH": chief_standin.install(ctrl.claude), "GREENLIGHT_WARM_CHIEF": "0", "GREENLIGHT_TMUX_SOCKET": f"gl-ios-fixture-{os.getpid()}"}
    phone_live.connect = ctrl.voice.connect  # only override the real connector in this disposable host process
    phone_api_mod.PUSH_SECS, phone_push.settings, phone_push.send = 0.5, dict, ctrl.push
    phone_loft.snapshot, phone_loft.FRESH_SECS = ctrl.snapshot, 0
    greenlight.orca, pane_ask.waiting_term = ctrl.orca, ctrl.term  # no Orca and no tmux: the agents here are lists of lines
    greenlight.remember_ask = pane_ask._note_answer = pane_ask.pending_questions = lambda *_, **__: None
    pane_ask._picker_closed = lambda *_, **__: True
    phone_center.last_said = lambda _path: "The slow part is reading the session on every page. I can keep it in memory or in the database."
    print(control_server(ctrl), flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        sys.stdin.read()
    ctrl.stop()
    ctrl.quiet()
    return 0


def _stop_workers(workers: list[subprocess.Popen[str]], timeout: float = 3.0) -> None:
    """Gracefully stop host workers, killing and reaping any that ignore stdin EOF."""
    for w in workers:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            if w.stdin:
                w.stdin.close()
            w.wait(timeout=timeout)
        if w.poll() is None:
            with contextlib.suppress(OSError):
                w.kill()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                w.wait(timeout=timeout)


def _spawn_host_worker(host_label: str, home: Path, stdin: int = subprocess.PIPE, alive: int | None = None) -> tuple[subprocess.Popen[str], str]:
    """It stops once `stdin` closes. `alive`: the end of a pipe it holds for as long as it runs."""
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--host-worker", host_label, str(home)],
        stdin=stdin, stdout=subprocess.PIPE, text=True, pass_fds=() if alive is None else (alive,),
    )
    assert proc.stdout is not None
    try:
        url = proc.stdout.readline().strip()
    except BaseException:  # the run was stopped: it needn't wait for a host that isn't up
        proc.kill()
        raise
    if not url:
        proc.kill()
        raise RuntimeError(f"host worker {host_label!r} exited before printing its control URL")
    return proc, url


def _run_janitor(project: str, keep: bool, hosts: int) -> int:
    """Make a run's temporary folder, print it, and clean up once the run's end of the pipe closes, however it ended. A timed-out gate's
    whole process tree is killed after a few seconds, less than a simulator takes to go, so this leaves that tree (a fork whose parent
    exits) and has all it needs loaded: the checkout may be deleted under it. The hosts can outlive the run, and write in the folder as they
    stop, so it goes only once `hosts`, a pipe whose other end they hold, has closed too (or a host has hung)."""
    import ios as ios_mod  # noqa: PLC0415

    if os.fork():
        os._exit(0)
    if home := os.environ.get("GREENLIGHT_HOME"):
        os.environ["GREENLIGHT_HOME"] = str(ROOT / home)  # as ios.py, which runs in ROOT, reads it
    os.chdir("/")
    owned_root = Path(tempfile.mkdtemp(prefix="gl-phone-"))
    try:
        print(owned_root, flush=True)
        sys.stdin.read()
        if not keep:
            ios_mod.cleanup_workspace(project)
    finally:
        select.select([hosts], [], [], 30)
        shutil.rmtree(owned_root, ignore_errors=True)
    return 0


def _start_janitor(project: str, keep: bool) -> tuple[subprocess.Popen[str], Path, int]:
    """The process, the folder, and the end of the pipe the hosts are to hold."""
    hosts, alive = os.pipe()
    p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--janitor", project, str(hosts), *(["--keep"] if keep else [])],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True, pass_fds=(hosts,))
    os.close(hosts)
    assert p.stdout is not None
    folder = p.stdout.readline().strip()
    p.wait()  # the fork is on its own once its parent is gone
    if not folder:
        raise RuntimeError("the cleanup process didn't start")
    return p, Path(folder), alive


def _finish_janitor(p: subprocess.Popen[str], alive: int) -> None:
    """Have it clean up now, and wait until it has."""
    assert p.stdin is not None and p.stdout is not None
    os.close(alive)
    p.stdin.close()
    p.stdout.read()


def ios(env, *args):
    from run_py_tests import run_in_group  # noqa: PLC0415 - a stopped run takes ios.py's xcodebuild with it
    _, out, err, _ = run_in_group([sys.executable, str(ROOT / "scripts/ios.py"), *args, "--json"], cwd=ROOT, env=env)
    try:
        return json.loads(out)
    except ValueError:
        return {"ok": False, "error": (err or out)[-2000:]}


def wait_for_push(udid, secs=240):
    """Whether the simulator's push service has its tokens, which takes a minute or more after a boot. iOS 27.3 never gives one to an app
    if SpringBoard last started before that, so the tests must not restart it any sooner."""
    end = time.monotonic() + secs
    while time.monotonic() < end:
        with contextlib.suppress(subprocess.TimeoutExpired):
            log = subprocess.run(["xcrun", "simctl", "spawn", udid, "log", "show", "--last", "1h", "--style", "compact", "--predicate",
                                  'process == "apsd" AND eventMessage CONTAINS "Token acknowledged by"'], capture_output=True, text=True, timeout=60, check=False)
            if "Token acknowledged by com." in log.stdout:  # the first line repeats the predicate
                return True
        time.sleep(2)
    return False


def export_shots(bundle, out):
    """The screenshots the tests attached, by name."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["xcrun", "xcresulttool", "export", "attachments", "--path", bundle, "--output-path", tmp], check=True, capture_output=True, text=True)
        out.mkdir(parents=True, exist_ok=True)
        for test in json.loads((Path(tmp) / "manifest.json").read_text()):
            for a in test["attachments"]:
                name = a["suggestedHumanReadableName"]
                if name.startswith("shot-"):
                    shutil.copy(Path(tmp) / a["exportedFileName"], out / (name.removeprefix("shot-").split("_")[0].removesuffix(".png") + ".png"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--shots", type=Path)
    ap.add_argument("--preboot", action="store_true", help="wait for a cold simulator and its push service before xcodebuild starts its launch timer")
    ap.add_argument("--only", default="")
    ap.add_argument("--skip", default="")
    ap.add_argument("--show-secs", type=int, default=SHOW_SECS[0], help="seconds a test may wait for something to show; more only for a Mac known to be slow")
    ap.add_argument("--device", default="")
    ap.add_argument("--xctestrun", default="", help="run prebuilt tests via test-without-building instead of compiling")
    # One by default: a clone starts cold, and for its first minute or so a cold simulator gives out no push token, which fails the first push tests.
    ap.add_argument("--workers", type=int, default=1, help="simulators to spread the tests over")
    ap.add_argument("--host-worker", nargs=2, metavar=("NAME", "HOME"), help=argparse.SUPPRESS)
    ap.add_argument("--janitor", nargs=2, metavar=("PROJECT", "HOSTS"), help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.workers < 1:
        ap.error("--workers must be at least 1")
    if not SHOW_SECS[0] <= a.show_secs <= SHOW_SECS[1]:
        ap.error("--show-secs must be from {} to {}".format(*SHOW_SECS))
    if a.host_worker:
        return _run_host_worker(a.host_worker[0], Path(a.host_worker[1]))
    sys.path.insert(0, str(ROOT / "scripts"))
    if a.janitor:
        return _run_janitor(a.janitor[0], a.keep, int(a.janitor[1]))
    from tryout import _unwind_on_kill  # noqa: PLC0415
    with _unwind_on_kill():
        return _run(a)


def _run(a: argparse.Namespace) -> int:
    real_env = os.environ | {"TEST_RUNNER_GL_SHOW_SECS": str(a.show_secs)}  # what ios.py runs with: its simulators and builds live in the real home
    workers: list[subprocess.Popen[str]] = []
    project, t0 = str(ROOT / "ios"), time.monotonic()
    janitor, owned_root, alive = _start_janitor(project, a.keep)
    r: dict = {"ok": False}
    until, end = os.pipe()
    running = os.fdopen(end, "w")  # closing it stops every host, also one a SIGTERM kept out of `workers`: the cleanup waits for them all
    try:
        for env, label in (("TEST_RUNNER_GL_CONTROL", "studio"), ("TEST_RUNNER_GL_CONTROL2", "mini")):
            urls = []
            for i in range(a.workers):  # a pair of hosts for each simulator
                w, url = _spawn_host_worker(label, _make_owned_home(owned_root / str(i), label), until, alive)
                workers.append(w)
                urls.append(url)
            real_env[env] = ",".join(urls)
        if not a.xctestrun:
            subprocess.run(["xcodegen", "generate", "--quiet"], cwd=project, check=True)  # project.yml may have changed since the last one
        device = ["--device", a.device] if a.device else []
        if a.preboot:
            r = ios(real_env, "sim", "boot", "--cold", "--cwd", project, *device)
            if r.get("ok") and r.get("udid") and not wait_for_push(r["udid"]):
                print("the simulator's push service never got a token; the push tests may fail", file=sys.stderr)
        if not a.preboot or r.get("ok"):
            r = ios(real_env, "test", "--cold", "--cwd", project, "--workers", str(a.workers), "--each-test-secs", str(EACH_TEST_SECS),
                    "--suite-secs", str(SUITE_SECS), *(["--only", a.only] if a.only else []), *(["--skip", a.skip] if a.skip else []),
                    *(["--xctestrun", a.xctestrun] if a.xctestrun else []), *device)
        counts = r.get("tests") or {}
        if (a.only or a.skip) and r.get("ok") and (not counts.get("passed") or counts.get("skipped")):
            r.update(ok=False, error="Selected iPhone tests did not all run")
        if a.shots and r.get("result_bundle"):
            try:
                export_shots(r["result_bundle"], a.shots)
            except Exception as e:  # noqa: BLE001 - a run cut short leaves a bundle that can't be read
                r["shots_error"] = ((getattr(e, "stderr", "") or "").strip() or repr(e))[-300:]
                r["ok"] = False  # and the bundle stays, the only copy of them
    finally:
        try:
            running.close()
            _stop_workers(workers, timeout=12)  # it lets Chief finish
        finally:  # a SIGTERM may have cut that short; there is no second one
            running.close()
            _stop_workers(workers, timeout=12)
            _finish_janitor(janitor, alive)
    if r.get("ok") and r.get("result_bundle"):
        with contextlib.suppress(OSError):
            shutil.rmtree(r.pop("result_bundle"))  # a passing run's is only disk
    print(json.dumps({k: r.get(k) for k in ("ok", "tests", "build_errors", "error", "log", "shots_error", "result_bundle")}, indent=1))
    print(f"{'ok' if r.get('ok') else 'FAILED'}: iPhone tests, {time.monotonic() - t0:.0f}s")
    if r.get("ok"):
        return 0
    found = [*(r.get("build_errors") or []), *((r.get("tests") or {}).get("failures") or [])]
    first = next((e["message"] for e in found if e.get("message")), "")
    print(f"iPhone tests failed: {(first or r.get('shots_error') or r.get('error') or 'see ' + str(r.get('log')))[:180]}", file=sys.stderr)  # what a gate quotes
    return 1


if __name__ == "__main__":
    sys.exit(main())
