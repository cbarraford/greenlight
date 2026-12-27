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
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNED_MARKER = ".gl-ios-fixture-owned"

ACTS = [{"id": "tell", "label": "Retry it", "say": "Run the job again.", "does": "The agent runs the same job once more"},
        {"id": "leave", "label": "Leave it", "say": "", "does": "Nothing happens"}]
ASKS = {
    "job": ("agent-stuck", "The nightly job failed twice. Run it again?", ACTS),
    "long": ("agent-stuck", "The import finished with 14 rows it couldn't read. Keep the rows it did read, or throw the import away and start again?",
             [{**ACTS[0], "label": "Keep the rows it could read and list the others"}, {**ACTS[1], "label": "Throw it away and start again"}]),
    "merge": ("merge", "Merge the search index rewrite?", [{"id": "merge", "label": "Merge it", "say": "", "does": "Merges the pull request"}]),
    "part": ("agent-stuck", "The release notes are ready. What next?", [*ACTS, {"id": "tell", "label": "Merge it", "say": "Merge it.", "does": "Merges the pull request"}]),
}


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
        """The real one, except `cut` drops an answer reply, `delay` slows one request, `fail` returns one 503, and a click on Allow
        lands before the phone hears that it paired."""
        cut = False
        delay_path = ""
        delay_secs = 0.0
        fail_path = ""

        def parse_request(self):
            """A host that is down answers nothing, on a connection it already had either."""
            up = self.server.fileno() != -1
            if not up:
                self.close_connection = True
            ok = up and super().parse_request()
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
            super().do_GET()

        def _reply(self, code, obj, etag=""):
            if Handler.cut and self.command == "POST" and self.path.endswith("/answer"):
                Handler.cut = False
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
        self.home = home
        self.decisions = decisions_mod
        self.phone_api = phone_api_mod
        self.handler_cls = _make_handler(phone_api_mod)
        self.srv, self.port, self.pushed = None, 0, []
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

    def _click_allow(self, device, _name):
        """The person at the host, asked through the hook the Mac's dialog uses."""
        self.phone_api.allow(device)

    def stop(self, **_):
        if self.srv:
            self.srv.stopped.set()
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def reset(self, **_):
        """An empty host with no phones, and a pairing code."""
        _assert_owned(self.home)
        self.stop()
        self.pushed = []
        self.handler_cls.cut = False
        self.somebody_here = True
        self.handler_cls.delay_secs = 0.0
        self.handler_cls.delay_path = ""
        self.handler_cls.fail_path = ""
        for f in self.home.iterdir():
            if f.name == OWNED_MARKER:
                continue
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        (self.home / "config.json").write_text(json.dumps({"phone": {"enabled": True}, "away": {"enabled": False}}), encoding="utf-8")
        self.start()
        return self.code()

    def code(self, **_):
        return {"url": f"http://127.0.0.1:{self.port}", "code": self.phone_api.new_code()}

    def ask_first(self, **_):
        """Nobody is at the host: a new phone waits until `allow`. Until the next `reset`."""
        self.somebody_here = False
        if self.srv:
            self.srv.confirm = None

    def allow(self, **_):
        return {"allowed": [d for d in waiting(self.phone_api) if self.phone_api.allow(d)]}

    def ask(self, name, mins="12", id="", **_):  # noqa: A002
        kind, question, acts = ASKS[name]
        with self.decisions.book() as recs:
            rec = self.decisions.record(f"{question}\nOptions: {' | '.join(a['label'] for a in acts)}", "ping", f"@t:{name}", [], kind)
            qid = id or f"{len(recs) + 0xabc:x}-1"
            rec |= {"id": qid, "shown": [a["label"] for a in acts], "acts": acts, "ts": rec["ts"] - 60 * int(mins)}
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

    def cut(self, **_):
        self.handler_cls.cut = True

    def delay(self, secs="1.5", path="", **_):
        self.handler_cls.delay_secs = float(secs)
        self.handler_cls.delay_path = path

    def fail(self, path="/v1/questions", **_):
        self.handler_cls.fail_path = path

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

    def state(self, **_):
        """What the host recorded: each question's answer and whether a phone gave it, and the phones it knows, with how many take pushes."""
        f = self.home / "phone.json"
        phones = json.loads(f.read_text(encoding="utf-8"))["devices"] if f.exists() else []
        return {"answers": [f"{r['answer']}, {'phone' if r.get('device') else 'mac'}" for r in self.decisions.load() if r.get("answer")], "phones": len(phones),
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
    ctrl = Control(home, decisions_mod, phone_api_mod)
    import phone_push  # noqa: PLC0415
    phone_api_mod.PUSH_SECS, phone_push.settings, phone_push.send = 0.5, dict, ctrl.push
    print(control_server(ctrl), flush=True)
    with contextlib.suppress(KeyboardInterrupt):
        sys.stdin.read()
    ctrl.stop()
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


def _spawn_host_worker(host_label: str, home: Path) -> tuple[subprocess.Popen[str], str]:
    proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--host-worker", host_label, str(home)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    assert proc.stdout is not None
    url = proc.stdout.readline().strip()
    if not url:
        proc.kill()
        raise RuntimeError(f"host worker {host_label!r} exited before printing its control URL")
    return proc, url


def _run_janitor(project: str, keep: bool) -> int:
    """Make a run's temporary folder, print it, and clean up once the run's end of the pipe closes, however it ended. A timed-out gate's
    whole process tree is killed after a few seconds, less than a simulator takes to go, so this leaves that tree (a fork whose parent
    exits) and has all it needs loaded: the checkout may be deleted under it."""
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
        shutil.rmtree(owned_root, ignore_errors=True)
    return 0


def _start_janitor(project: str, keep: bool) -> tuple[subprocess.Popen[str], Path]:
    p = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--janitor", project, *(["--keep"] if keep else [])],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
    assert p.stdout is not None
    folder = p.stdout.readline().strip()
    p.wait()  # the fork is on its own once its parent is gone
    if not folder:
        raise RuntimeError("the cleanup process didn't start")
    return p, Path(folder)


def _finish_janitor(p: subprocess.Popen[str]) -> None:
    """Have it clean up now, and wait until it has."""
    assert p.stdin is not None and p.stdout is not None
    p.stdin.close()
    p.stdout.read()


def ios(env, *args):
    from run_py_tests import run_in_group  # noqa: PLC0415 - a stopped run takes ios.py's xcodebuild with it
    _, out, err, _ = run_in_group([sys.executable, str(ROOT / "scripts/ios.py"), *args, "--json"], cwd=ROOT, env=env)
    try:
        return json.loads(out)
    except ValueError:
        return {"ok": False, "error": (err or out)[-2000:]}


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
    ap.add_argument("--only", default="")
    ap.add_argument("--device", default="")
    ap.add_argument("--host-worker", nargs=2, metavar=("NAME", "HOME"), help=argparse.SUPPRESS)
    ap.add_argument("--janitor", metavar="PROJECT", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.host_worker:
        return _run_host_worker(a.host_worker[0], Path(a.host_worker[1]))
    sys.path.insert(0, str(ROOT / "scripts"))
    if a.janitor:
        return _run_janitor(a.janitor, a.keep)
    from tryout import _unwind_on_kill  # noqa: PLC0415
    with _unwind_on_kill():
        return _run(a)


def _run(a: argparse.Namespace) -> int:
    real_env = dict(os.environ)  # what ios.py runs with: its simulators and builds live in the real home
    workers: list[subprocess.Popen[str]] = []
    project, t0 = str(ROOT / "ios"), time.monotonic()
    janitor, owned_root = _start_janitor(project, a.keep)
    r: dict = {"ok": False}
    try:
        studio_home = _make_owned_home(owned_root, "studio")
        mini_home = _make_owned_home(owned_root, "mini")
        w1, url1 = _spawn_host_worker("studio", studio_home)
        workers.append(w1)
        w2, url2 = _spawn_host_worker("mini", mini_home)
        workers.append(w2)
        real_env["TEST_RUNNER_GL_CONTROL"] = url1
        real_env["TEST_RUNNER_GL_CONTROL2"] = url2
        subprocess.run(["xcodegen", "generate", "--quiet"], cwd=project, check=True)  # project.yml may have changed since the last one
        r = ios(real_env, "test", "--cwd", project, *(["--only", a.only] if a.only else []), *(["--device", a.device] if a.device else []))
        if a.shots and r.get("result_bundle"):
            try:
                export_shots(r["result_bundle"], a.shots)
            except Exception as e:  # noqa: BLE001 - a run cut short leaves a bundle that can't be read
                r["shots_error"] = ((getattr(e, "stderr", "") or "").strip() or repr(e))[-300:]
                r["ok"] = False  # and the bundle stays, the only copy of them
    finally:
        try:
            _stop_workers(workers)
        finally:
            _finish_janitor(janitor)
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
