"""Runs the iPhone app's tests (ios/) in a simulator against a real phone server with a throwaway GREENLIGHT_HOME.

    python3 tests/ios_fixture.py [--keep] [--shots DIR] [--only GreenlightUITests/PairAndAnswer/testX] [--device NAME]

The tests drive the host through a second server on 127.0.0.1, whose address they get in GL_CONTROL: `Control` below, one method per
path. It has no part in the product. `--keep` leaves the simulator and its build for the next run; without it both are deleted."""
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
REAL_ENV = dict(os.environ)  # what ios.py runs with: its simulators and builds live in the real home
if __name__ == "__main__":
    os.environ["GREENLIGHT_HOME"] = tempfile.mkdtemp(prefix="gl-phone-")
HOME = Path(os.environ["GREENLIGHT_HOME"])
sys.path.insert(0, str(ROOT / "scripts"))

import auto  # noqa: E402
import decisions  # noqa: E402
import microtick  # noqa: E402
import phone_api  # noqa: E402

ACTS = [{"id": "tell", "label": "Retry it", "say": "Run the job again.", "does": "The agent runs the same job once more"},
        {"id": "leave", "label": "Leave it", "say": "", "does": "Nothing happens"}]
ASKS = {
    "job": ("agent-stuck", "The nightly job failed twice. Run it again?", ACTS),
    "long": ("agent-stuck", "The import finished with 14 rows it couldn't read. Keep the rows it did read, or throw the import away and start again?",
             [{**ACTS[0], "label": "Keep the rows it could read and list the others"}, {**ACTS[1], "label": "Throw it away and start again"}]),
    "merge": ("merge", "Merge the search index rewrite?", [{"id": "merge", "label": "Merge it", "say": "", "does": "Merges the pull request"}]),
    "part": ("agent-stuck", "The release notes are ready. What next?", [*ACTS, {"id": "tell", "label": "Merge it", "say": "Merge it.", "does": "Merges the pull request"}]),
}


class Handler(phone_api.Handler):
    """The real one, except that `cut` drops the connection after an answer is recorded and before its reply leaves."""
    cut = False

    def parse_request(self):
        """A host that is down answers nothing, on a connection it already had either."""
        up = self.server.fileno() != -1
        if not up:
            self.close_connection = True
        return up and super().parse_request()

    def _reply(self, code, obj, etag=""):
        if Handler.cut and self.command == "POST" and self.path.endswith("/answer"):
            Handler.cut = False
            raise ConnectionResetError
        super()._reply(code, obj, etag)


class Control:
    """The host, as a test moves it."""
    def __init__(self):
        self.srv, self.port = None, 0
        self.start()

    def start(self, **_):
        if not self.srv:
            self.srv = phone_api.Server(self.port)
            self.srv.RequestHandlerClass = Handler
            self.port = self.srv.server_address[1]
            threading.Thread(target=self.srv.serve_forever, args=(0.02,), daemon=True).start()

    def stop(self, **_):
        if self.srv:
            self.srv.shutdown()
            self.srv.server_close()
            self.srv = None

    def reset(self, **_):
        """An empty host with no phones, and a pairing code."""
        self.stop()
        Handler.cut = False
        for f in HOME.iterdir():
            shutil.rmtree(f) if f.is_dir() else f.unlink()
        (HOME / "config.json").write_text(json.dumps({"phone": {"enabled": True}}))
        self.start()
        return self.code()

    def code(self, **_):
        return {"url": f"http://127.0.0.1:{self.port}", "code": phone_api.new_code()}

    def ask(self, name, mins="12", **_):
        kind, question, acts = ASKS[name]
        with decisions.book() as recs:
            rec = decisions.record(f"{question}\nOptions: {' | '.join(a['label'] for a in acts)}", "ping", f"@t:{name}", [], kind)
            rec |= {"id": f"{len(recs) + 0xabc:x}-1", "shown": [a["label"] for a in acts], "acts": acts, "ts": rec["ts"] - 60 * int(mins)}
            recs.append(rec)
        return {"id": rec["id"]}

    def change(self, id, **_):  # noqa: A002
        """The same question, now with other words."""
        with decisions.book() as recs:
            rec = next(r for r in recs if r["id"] == id)
            rec["question"] = rec["question"].replace("failed twice", "failed three times")

    def answer(self, id, text, **_):  # noqa: A002
        """An answer from the Mac app."""
        rec = next(r for r in decisions.load() if r["id"] == id)
        return decisions.deliver(f'{decisions.REPLY["notification"]}{rec["question"]}")\n{text}')

    def cut(self, **_):
        Handler.cut = True

    def revoke(self, **_):
        for d in json.loads((HOME / "phone.json").read_text())["devices"]:
            phone_api.revoke(d["id"])

    def state(self, **_):
        """What the host recorded: each question's answer and whether a phone gave it, and the phones it knows."""
        f = HOME / "phone.json"
        phones = json.loads(f.read_text())["devices"] if f.exists() else []
        return {"answers": [f"{r['answer']}, {'phone' if r.get('device') else 'mac'}" for r in decisions.load() if r.get("answer")], "phones": len(phones)}


def control_server(control):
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

    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{s.server_address[1]}"


def ios(*args):
    p = subprocess.run([sys.executable, str(ROOT / "scripts/ios.py"), *args, "--json"], cwd=ROOT, env=REAL_ENV, capture_output=True, text=True, check=False)
    try:
        return json.loads(p.stdout)
    except ValueError:
        return {"ok": False, "error": (p.stderr or p.stdout)[-2000:]}


def export_shots(bundle, out):
    """The screenshots the tests attached, by name."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["xcrun", "xcresulttool", "export", "attachments", "--path", bundle, "--output-path", tmp], check=True, capture_output=True)
        out.mkdir(parents=True, exist_ok=True)
        for test in json.loads((Path(tmp) / "manifest.json").read_text()):
            for a in test["attachments"]:
                name = a["suggestedHumanReadableName"]
                if name.startswith("shot-"):
                    shutil.copy(Path(tmp) / a["exportedFileName"], out / (name.removeprefix("shot-").split("_")[0] + ".png"))


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("--shots", type=Path)
    ap.add_argument("--only", default="")
    ap.add_argument("--device", default="")
    a = ap.parse_args()
    microtick.orchestrator_enabled = lambda *_, **__: True
    microtick.queue = auto.drain_microticks = lambda *_, **__: None  # nothing here carries an answer out
    phone_api.host_name = lambda: "studio"
    REAL_ENV["TEST_RUNNER_GL_CONTROL"] = control_server(Control())
    project, t0 = str(ROOT / "ios"), time.monotonic()
    subprocess.run(["xcodegen", "generate", "--quiet"], cwd=project, check=True)  # project.yml may have changed since the last one
    try:
        r = ios("test", "--cwd", project, *(["--only", a.only] if a.only else []), *(["--device", a.device] if a.device else []))
        if a.shots and r.get("result_bundle"):
            export_shots(r["result_bundle"], a.shots)
    finally:
        if not a.keep:
            ios("cleanup", project)
        shutil.rmtree(HOME, ignore_errors=True)
    if r.get("ok") and r.get("result_bundle"):
        with contextlib.suppress(OSError):
            shutil.rmtree(r["result_bundle"])  # a passing run's is only disk
    print(json.dumps({k: r.get(k) for k in ("ok", "tests", "build_errors", "error", "log")}, indent=1))
    print(f"{'ok' if r.get('ok') else 'FAILED'}: iPhone tests, {time.monotonic() - t0:.0f}s")
    return 0 if r.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
