#!/usr/bin/env python3
"""A real update, N to N+1, with work going on (#818): "restarting is safe" is a promise, so this is what keeps it.

    update_proof.py build <release .zip> <out dir> <feed dir> [bundle id]   the bundles and the feeds, from one compiled app
    update_proof.py run <out dir> <feed dir> <app> <shots dir> [ssh]        the updates (update-proof.yml, on a throwaway runner);
                                                                           <app> is where it's installed, `ssh`: its backend is on another host

The app is a release one but for what a feed of our own needs: its public key and GreenlightFeed. Nothing in it knows it's a test.
It's driven through its windows with accessibility (app/Tools/gl-sim.swift) and judged from outside: its processes, tmux, its log.
"""
import base64
import contextlib
import hashlib
import json
import os
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests")]
import ed25519  # noqa: E402
import ssh_loopback  # noqa: E402

BUILDS = {"old": 1, "crash": 2, "good": 3}


def sh(*a, **k) -> str:
    return subprocess.run([str(x) for x in a], check=True, stdout=subprocess.PIPE, text=True, **k).stdout


def version(build: int) -> str:
    return f"main-{build}-abcdef{build}"


# ---- build

def bundle(base: Path, out: Path, name: str, feeds: Path, pub: bytes, ident: str) -> Path:
    """The release app restamped as another build, with our feed and key, and signed again."""
    build, d = BUILDS[name], out / name
    sh("ditto", "-x", "-k", base, d)
    app, ver = d / "Greenlight.app", version(build)
    res = app / "Contents/Resources"
    tgz = json.loads(sh(sys.executable, ROOT / "scripts/release.py", "backend", "--version", ver, "--out", out))["path"]
    shutil.copy(tgz, res / "backend.tar.gz")
    (res / "VERSION").write_text(ver + "\n")
    (res / "feed-key.pub").write_text(pub.hex() + "\n")
    plist = app / "Contents/Info.plist"
    info = plistlib.loads(plist.read_bytes())
    info |= {"CFBundleVersion": str(build), "GreenlightFeed": feeds.as_uri()} | ({"CFBundleIdentifier": ident} if ident else {})
    plist.write_bytes(plistlib.dumps(info))
    if name == "crash":
        sh("swiftc", "-target", "arm64-apple-macos15", "-o", app / "Contents/MacOS/Greenlight", "-", input="import Darwin\nexit(1)\n")
    sh("codesign", "--force", "--preserve-metadata=entitlements,flags", "--sign", "-", app)
    zip_ = out / f"Greenlight-{ver}.zip"
    sh("ditto", "-c", "-k", "--keepParent", app, zip_)
    return zip_


def feed(out: Path, name: str, feeds: Path, key: bytes, zip_: Path) -> dict:
    """release.py's own feed for the build, with its https URLs pointed at the feed folder and signed again."""
    ver, f = version(BUILDS[name]), out / f"{name}.json"
    (out / "notes.md").write_text(f"- A change in build {BUILDS[name]}\n")
    sh(sys.executable, ROOT / "scripts/release.py", "feed", "--channel", "main", "--version", ver, "--build", BUILDS[name], "--commit", "a" * 40,
       "--app", zip_, "--backend", out / f"greenlight-backend-{ver}.tar.gz", "--signing", "adhoc", "--notes", out / "notes.md",
       "--base-url", "https://feed.invalid", "--out", f, env={**os.environ, "GREENLIGHT_FEED_KEY": key.hex()})
    body = json.loads(base64.b64decode(json.loads(f.read_text())["body"]))
    for part in ("app", "backend"):
        body[part]["url"] = body[part]["url"].replace("https://feed.invalid", feeds.as_uri())
    sign(body, key, f)
    return body


def sign(body: dict, key: bytes, f: Path) -> None:
    raw, pub = json.dumps(body).encode(), ed25519.public_key(key)
    f.write_text(json.dumps({"body": base64.b64encode(raw).decode(), "sig": base64.b64encode(ed25519.sign(key, raw)).decode(),
                             "key": hashlib.sha256(pub).hexdigest()[:16]}))


def build(base: Path, out: Path, feeds: Path, ident: str = "") -> None:
    key = secrets.token_bytes(32)
    out.mkdir(parents=True)
    pub = ed25519.public_key(key)
    zips = {n: bundle(base, out, n, feeds, pub, ident) for n in BUILDS}
    feed(out, "crash", feeds, key, zips["crash"])
    good = feed(out, "good", feeds, key, zips["good"])
    # the good one again, spoiled: signed by someone else, and naming a file that isn't the one there
    signed = json.loads((out / "good.json").read_text())
    (out / "bad_sig.json").write_text(json.dumps(signed | {"sig": base64.b64encode(ed25519.sign(secrets.token_bytes(32), base64.b64decode(signed["body"]))).decode()}))
    sign(good | {"app": good["app"] | {"sha256": "0" * 64}}, key, out / "bad_file.json")


# ---- run

HOME = Path.home()
# The app's own server, on either host: it passes its name along, whatever the host's environment says
TMUX = f"PATH=$PATH:/opt/homebrew/bin tmux -L {os.environ.get('GREENLIGHT_TMUX_SOCKET', 'greenlight')}"
# What must still be there after a restart: something at work in a terminal, with more behind it than fits the screen
AGENT = """seq -f 'line %g of the scrollback' 1 400
while :; do n=$((n+1)); echo "tick $n"; echo "$$ $n" > ~/agent.now; mv ~/agent.now ~/agent; sleep 0.2; done
"""


class App:
    """The installed app, by its windows, its processes and what it wrote. `on` runs a command where its backend is."""

    def __init__(self, out: Path, feeds: Path, app: Path, shots: Path, on):
        self.out, self.feeds, self.app, self.shots, self.on = out, feeds, app, shots, on
        self.ident = plistlib.loads((out / "old/Greenlight.app/Contents/Info.plist").read_bytes())["CFBundleIdentifier"]
        self.log = HOME / "Library/Logs/Greenlight/app.jsonl"
        self.shot_n = 0

    # -- its windows

    def ui(self, *a) -> dict:
        p = subprocess.run([str(self.out / "gl-sim"), a[0], "--pid", str(self.pid() or 0), *map(str, a[1:])], capture_output=True, text=True, timeout=60)
        return json.loads(p.stdout or "{}")

    def nodes(self) -> list[dict]:
        todo, found = [self.ui("tree", "--max-depth", 20).get("tree") or {}], []
        while todo:
            n = todo.pop()
            found.append(n)
            todo += n.get("children") or []
        return found

    def shows(self, text: str) -> bool:
        return any(text in str(n.get(k, "")) for n in self.nodes() for k in ("title", "label", "value"))

    def press(self, label: str, secs: float = 60) -> None:
        wait(f"a {label!r} to press", lambda: self.ui("press", "--label", label).get("code") in (0, -25204), secs)  # -25204: it quit as it was pressed

    def windows(self) -> dict:
        return {n["title"]: n["frame"] for n in self.nodes() if n.get("role") == "AXWindow" and n.get("title")}

    def shot(self, name: str) -> None:
        self.shot_n += 1
        subprocess.run(["screencapture", "-x", str(self.shots / f"{self.shot_n:02}-{name}.png")])

    # -- everything else about it

    def pid(self) -> int:
        exe = str(self.app / "Contents/MacOS/Greenlight")
        return next((int(p) for p, _, c in (ln.strip().partition(" ") for ln in sh("ps", "-axo", "pid=,comm=").splitlines()) if c.strip() == exe), 0)

    def events(self) -> list[dict]:
        return [json.loads(ln) for ln in self.log.read_text().splitlines()] if self.log.exists() else []

    def outcome(self, since: int, kind: str, want: str, secs: float = 60) -> None:
        def got() -> list:
            return [e.get("outcome") for e in self.events()[since:] if e["kind"] == kind]
        wait(f"{kind} {want}", lambda: want in got(), secs, got)

    def default(self, key: str) -> str:
        return subprocess.run(["defaults", "read", self.ident, key], capture_output=True, text=True).stdout.strip()

    def installed(self) -> tuple[int, str]:
        """The app's build, and the backend's version."""
        return int(plistlib.loads((self.app / "Contents/Info.plist").read_bytes())["CFBundleVersion"]), self.on("basename $(readlink ~/.greenlight/code/current)").strip()

    def check(self, feed: str) -> int:
        """Check for Updates… with this feed out; how many events there were before."""
        d = self.feeds / "feed-main"
        d.mkdir(exist_ok=True)
        shutil.copy(self.out / f"{feed}.json", d / "channel-main.json")
        n = len(self.events())
        self.press("Check for Updates…")
        return n

    def agent(self) -> tuple[int, int]:
        pid, n = self.on("cat ~/agent").split()
        assert self.on(f"ps -o pid= -p {pid}").strip() == pid, "the agent is gone"
        return int(pid), int(n)


def wait(what: str, ok, secs: float = 60, seen=lambda: "") -> None:
    end = time.monotonic() + secs
    while not ok():
        if time.monotonic() > end:
            raise TimeoutError(f"never: {what} {seen()}")
        time.sleep(0.5)


def first_install(a: App) -> None:
    sh("ditto", a.out / "old/Greenlight.app", a.app)
    sh("open", "-n", a.app)
    wait("the app", a.pid)
    assert f"HOME={HOME}" in sh("ps", "eww", "-p", a.pid()).split(), "it isn't running in this home"
    a.press("Install Greenlight", 90)
    before = a.pid()
    a.press("Reopen Greenlight", 180)
    wait("a new Greenlight", lambda: a.pid() not in (0, before))
    wait("Chief", lambda: a.shows("Talk to Greenlight…") or a.ui("type", "--label", "Talk to Greenlight…", "--text", "").get("ok"))
    assert a.installed() == (1, version(1)), a.installed()
    # Once, on its first launch, it looks for another agent manager on the host and opens Settings › Import over any other page.
    wait("the offer to import, made or not needed", lambda: a.default("importOffered") == "1")


def start_work(a: App) -> tuple[int, int]:
    """An agent in the app's own terminal, and its windows not where they'd open."""
    a.on("cat > ~/agent.sh", AGENT)
    wait("a terminal", lambda: a.on(f"{TMUX} list-clients -F '#{{session_name}}' 2>/dev/null || true").strip(), 90)
    session = a.on(f"{TMUX} list-clients -F '#{{session_name}}'").split()[0]
    a.on(f"{TMUX} send-keys -t '={session}:' 'sh ~/agent.sh' Enter")
    wait("the agent", lambda: a.on("cat ~/agent 2>/dev/null || true").strip())
    a.on(f"echo '{session}' > ~/agent.session")
    a.press("Settings…")
    wait("Settings", lambda: "Settings" in a.windows())
    a.ui("move", "--label", next(t for t in a.windows() if t.startswith("Greenlight ·")), "--x", 300, "--y", 90)  # off the hosted runner's 1024-wide screen, however small it opened
    a.ui("type", "--label", "Talk to Greenlight…", "--text", DRAFT)
    wait("the draft is saved", lambda: a.default("chatDraft") == DRAFT)
    return a.agent()


DRAFT = "A draft I haven't sent"


def same(a: App, was: dict, agent: tuple[int, int]) -> None:
    """What the update window promises: agents still at work, and windows, terminals and drafts where they were."""
    wait("the windows, where they were", lambda: was.items() <= a.windows().items(), 60, lambda: (was, a.windows()))
    wait("the draft", lambda: a.shows(DRAFT))
    now = a.agent()
    assert now[0] == agent[0], (agent, now)
    wait("the agent to go on", lambda: a.agent()[1] > now[1])
    session = a.on("cat ~/agent.session").strip()
    wait("its terminal in the app", lambda: session in a.on(f"{TMUX} list-clients -F '#{{session_name}}' 2>/dev/null || true").split())
    pane = a.on(f"{TMUX} capture-pane -p -S - -t '={session}:'").splitlines()
    assert "line 1 of the scrollback" in pane and f"tick {agent[1]}" in pane, pane[:5]


def turned_down(a: App, feed: str, kind: str) -> None:
    pid, was = a.pid(), a.installed()
    a.outcome(a.check(feed), kind, feed)
    wait("it says so", lambda: a.shows("Turned down an update"))
    a.shot(feed)
    time.sleep(5)
    assert (a.pid(), a.installed(), a.default("updateTried")) == (pid, was, ""), "something was installed"
    assert not a.shows("Restart now"), "it offers a bad update"


def restart(a: App, feed: str) -> int:
    n = a.check(feed)
    wait("the prompt", lambda: a.shows("Restarting is safe"), 90)
    a.shot(f"{feed}-prompt")
    a.press("Restart now")
    return n


def crashes(a: App, agent: tuple[int, int]) -> None:
    was, pid = a.windows(), a.pid()
    a.outcome(restart(a, "crash"), "rollback", "crash_loop", 180)
    wait("the old version, scripts too", lambda: a.pid() not in (0, pid) and a.installed() == (1, version(1)), seen=a.installed)
    assert a.default("updateSkip") == "2"
    a.shot("crash-rolled-back")
    a.press("Close")
    same(a, was, agent)
    a.outcome(a.check("crash"), "update_check", "newer")
    time.sleep(5)
    assert not a.shows("Restart now"), "it offers the build that crashed again"


def updates(a: App, agent: tuple[int, int]) -> None:
    a.ui("type", "--label", "Talk to Greenlight…", "--text", "wait for ~/go")
    a.press("Send")
    a.ui("type", "--label", "Queue a follow-up…", "--text", DRAFT)
    wait("the draft is saved", lambda: a.default("chatDraft") == DRAFT)
    was, pid = a.windows(), a.pid()
    a.outcome(restart(a, "good"), "update_apply", "ok", 180)
    assert a.pid() not in (0, pid) and a.installed() == (3, version(3)), a.installed()
    time.sleep(30)  # macOS looks again, 31 s after an app quit, at what it left running: the turn has to outlive that too
    assert not a.shows("Loopback reply."), "the turn didn't wait"
    assert a.installed() == (3, version(3)) and not (a.app.parent / f".{a.app.name}.old").exists(), "it was put back"
    a.on("touch ~/go")
    wait("Chief's reply, in the app", lambda: a.shows("Loopback reply."))
    same(a, was, agent)
    a.shot("updated")


@contextlib.contextmanager
def backend(ssh: bool):
    """Where the backend goes: here, or on a throwaway machine behind a real sshd (tests/ssh_loopback.py)."""
    claude = f"#!{sys.executable}\n" + re.sub(r"time\(\) \+ 30\b", "time() + 300", ssh_loopback.CLAUDE_SRC)
    if not ssh:
        ssh_loopback._script(HOME / ".local/bin/claude", claude)
        state = HOME / ".greenlight"
        state.mkdir(exist_ok=True)
        (state / "imported.json").write_text("{}")
        (state / "config.json").write_text(json.dumps({"harnesses": {"claude": {"bin": str(HOME / ".local/bin/claude")}}, "ade": "native"}))
        yield lambda cmd, stdin=None: sh("/bin/sh", "-c", cmd, input=stdin)
        return
    with ssh_loopback.Net("alpha") as net:
        m = net["alpha"]
        (m.home / ".claude/skills/greenlight").unlink()  # the app installs it
        ssh_loopback._script(m.home / ".local/bin/claude", claude)
        conf = HOME / ".ssh/config"  # the app uses the account's own ssh
        conf.parent.mkdir(mode=0o700, exist_ok=True)
        conf.write_text((net.root / "ssh_config").read_text())

        def on(cmd: str, stdin: str | None = None) -> str:
            p = m.sh(cmd, **({} if stdin is None else {"input": stdin}))
            p.check_returncode()
            return p.stdout
        yield on


def run(out: Path, feeds: Path, app: Path, shots: Path, where: str = "") -> None:
    hosted = os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    if not hosted and (where or not os.environ.get("CFFIXED_USER_HOME")):
        sys.exit("only on a GitHub-hosted runner: it installs an app and a backend in this account, and writes its ~/.ssh/config")
    shots.mkdir(parents=True, exist_ok=True)
    with backend(where == "ssh") as on:
        a = App(out, feeds, app, shots, on)
        if where == "ssh":
            sh("defaults", "write", a.ident, "host", "alpha")
        try:
            steps = [("install", first_install), ("bad signature", lambda a: turned_down(a, "bad_sig", "update_check")),
                     ("wrong hash", lambda a: turned_down(a, "bad_file", "update_download"))]
            for name, step in steps:
                step(a)
                print("ok ", name, flush=True)
            agent = start_work(a)
            crashes(a, agent)
            print("ok  a build that crashes: the old one is back, and work went on", flush=True)
            updates(a, agent)
            print("ok  the update: work went on, and everything is where it was", flush=True)
        except BaseException:
            a.shot("failed")
            (shots / "tree.json").write_text(json.dumps(a.nodes(), indent=1))
            raise
        finally:
            for f in (a.log, HOME / "Library/Application Support/Greenlight/update/update.log"):
                if f.exists():
                    shutil.copy(f, shots)


if __name__ == "__main__":
    if sys.argv[1:2] == ["build"] and len(sys.argv) in (5, 6):
        build(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]), *sys.argv[5:])
    elif sys.argv[1:2] == ["run"] and len(sys.argv) in (6, 7):
        run(*map(Path, sys.argv[2:6]), *sys.argv[6:])
    else:
        sys.exit(__doc__)
