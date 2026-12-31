"""Tests for scripts/web_env.py: web/full-stack detection, per-worktree ports + Compose isolation, .env.greenlight,
dev-server lifecycle via pane.py, healthcheck polling, Playwright evidence packs, and cleanup."""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

import ade_basement
import dash
import greenlight
import ios
import pane
import trust
import verify_grade
import web_env
from _gl.quick_http import QuickHTTPServer


def _mk(tmp_path: Path, name: str, files: dict[str, str]) -> Path:
    d = tmp_path / name
    d.mkdir()
    for rel, body in files.items():
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_text(body)
    return d


def _pkg(scripts: dict[str, str] | None = None, deps: dict[str, str] | None = None) -> str:
    return json.dumps({"name": "app", "scripts": scripts or {}, "devDependencies": deps or {}})


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server's naming
        if self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/slow")
            self.end_headers()
            return
        if self.path in ("/nothing", "/slow"):
            if self.path == "/slow":
                time.sleep(0.35)  # history changes while the redirect destination is pending
            self.send_response(204)
            self.end_headers()
            return
        if self.path in ("/client", "/history", "/stay", "/control", "/via-redirect"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            if self.path in ("/stay", "/control", "/via-redirect"):
                target = "/redirect" if self.path == "/via-redirect" else "/nothing"
                self.wfile.write(f"<script>setTimeout(() => location.assign('{target}'), 50)</script>".encode())
                if self.path != "/control":
                    self.wfile.write(b"<script>setTimeout(() => history.replaceState({}, '', location.href), 250)</script>")
            elif self.path == "/history":
                self.wfile.write(b"<script>setInterval(() => history.replaceState({}, '', location.href), 5)</script>")
            else:
                self.wfile.write(b"<script>setTimeout(() => location.replace('/missing'), 50)</script>")
            return
        if self.path == "/leave":  # loads here, then its own script goes to another origin
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(f"<script>setTimeout(() => location.replace('http://localhost:{self.server.server_port}/'), 50)</script>".encode())
            return
        if self.path in ("/away", "/home"):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{self.server.server_port}/" if self.path == "/away" else "/")
            self.end_headers()
            return
        code = {"/": 200, "/moved": 302, "/boom": 500}.get(self.path, 404)
        self.send_response(code)
        if code == 302:
            self.send_header("Location", "http://127.0.0.1:1/nowhere")
        self.end_headers()
        self.wfile.write(b"<!doctype html><title>t</title><h1>hi</h1>")

    def log_message(self, *_a):
        pass


@pytest.fixture()
def server():
    srv = QuickHTTPServer(("127.0.0.1", 0), _Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


# ---- Detection


def test_detects_frameworks_compose_config_and_non_web(gl_home, tmp_path):
    vite = _mk(tmp_path, "vite-app", {"package.json": _pkg({"dev": "vite"}, {"vite": "^5"}), "vite.config.ts": "", "pnpm-lock.yaml": ""})
    info = web_env.inspect_project(vite)
    assert info["is_web"] and info["frameworks"] == ["vite"] and info["package_manager"] == "pnpm"
    assert info["start"] == ["pnpm", "run", "dev", "--port", "{port}", "--strictPort"]
    assert info["start_source"] == "package.json:dev" and info["kinds"] == ["node"]

    nxt = _mk(tmp_path, "next-app", {"package.json": _pkg({"dev": "next dev"}), "next.config.mjs": ""})
    assert web_env.inspect_project(nxt)["start"] == ["npm", "run", "dev", "--", "-p", "{port}"]

    for fw in ("nuxt", "astro"):
        d = _mk(tmp_path, f"{fw}-app", {"package.json": _pkg({"dev": fw}), f"{fw}.config.ts": "", "yarn.lock": ""})
        assert web_env.inspect_project(d)["start"] == ["yarn", "run", "dev", "--port", "{port}"]

    plain = _mk(tmp_path, "express", {"package.json": _pkg({"start": "node server.js"})})
    pi = web_env.inspect_project(plain)
    assert pi["is_web"] and pi["frameworks"] == [] and pi["start"] == ["npm", "run", "start"]

    compose = _mk(tmp_path, "stack", {"compose.yaml": "services: {}\n"})
    ci = web_env.inspect_project(compose)
    assert ci["is_web"] and ci["compose_file"] == "compose.yaml" and ci["kinds"] == ["compose"]
    assert ci["start"] == ["docker", "compose", "-f", "compose.yaml", "up", "--remove-orphans"]
    assert ci["compose_project"].startswith("gl-stack-") and ci["compose_project"] == ci["compose_project"].lower()

    cfg = _mk(tmp_path, "custom", {".greenlight.json": json.dumps({"web": {
        "start": "make serve PORT={port} API={api_port}", "health_url": "http://127.0.0.1:{port}/healthz",
        "ports": ["api", "db", "cache", "Bad Name!"], "routes": ["/", "/about", "nope"], "ready_timeout": 5}})})
    trust.allow(str(cfg))  # approve fixture repo config (web is now trust-gated)
    cf = web_env.inspect_project(cfg)
    assert cf["is_web"] and cf["start"] == ["sh", "-c", "make serve PORT={port} API={api_port}"] and cf["start_source"] == "config"
    assert cf["port_names"] == ["web", "api", "db", "cache"] and cf["routes"] == ["/", "/about"] and cf["ready_timeout"] == 5

    lib = _mk(tmp_path, "lib", {"package.json": _pkg({"test": "jest"})})
    assert web_env.is_web_project(lib) is False and web_env.inspect_project(lib)["start"] is None
    assert web_env.is_web_project(tmp_path / "missing") is False
    assert web_env.workspace_env(lib) == {}


def test_global_config_and_package_json_guards(gl_home, tmp_path):
    (gl_home / "config.json").write_text(json.dumps({"web": {"routes": ["/dash"], "ready_timeout": "bad"}}))
    d = _mk(tmp_path, "g", {"package.json": "{not json"})
    info = web_env.inspect_project(d)
    assert info["routes"] == ["/dash"] and info["ready_timeout"] == web_env.DEFAULT_TIMEOUT
    assert info["is_web"] is False  # an unreadable package.json is no evidence


# ---- Port isolation


def test_deterministic_ports_across_sibling_worktrees(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    a = _mk(tmp_path, "wt-a", {"package.json": _pkg({"dev": "vite"})})
    b = _mk(tmp_path, "wt-b", {"package.json": _pkg({"dev": "vite"})})
    ra, rb = web_env.allocate(a), web_env.allocate(b)
    assert ra["block"] == web_env.home_block(a)
    # b gets its own hashed block, or (when the two slugs happen to hash alike) the next one after a's
    want_b = web_env.home_block(b)
    if want_b == ra["block"]:
        want_b = (want_b + 1) % web_env.NBLOCKS
    assert rb["block"] == want_b and rb["moved"] is (want_b != web_env.home_block(b))
    assert set(ra["ports"]) == {"web", "api", "db"}
    assert not set(ra["ports"].values()) & set(rb["ports"].values())
    assert ra["ports"]["api"] == ra["ports"]["web"] + 1 and ra["ports"]["db"] == ra["ports"]["web"] + 2
    assert all(web_env.PORT_BASE <= p < web_env.PORT_BASE + web_env.NBLOCKS * web_env.BLOCK for p in ra["ports"].values())
    assert web_env.allocate(a) == ra  # stable: persisted, never re-hashed
    data = json.loads(web_env.state_file().read_text())
    assert set(data) == {ios.canonical_ws_path(a), ios.canonical_ws_path(b)}

    env = web_env.workspace_env(a)
    assert env["GREENLIGHT_PORT"] == str(ra["ports"]["web"]) and env["GREENLIGHT_API_PORT"] == str(ra["ports"]["api"])
    assert env["GREENLIGHT_DB_PORT"] == str(ra["ports"]["db"]) and env["COMPOSE_PROJECT_NAME"] == web_env.compose_project(a)
    assert env["GREENLIGHT_WEB_URL"] == f"http://127.0.0.1:{ra['ports']['web']}/"
    assert env["COMPOSE_PROJECT_NAME"] != web_env.workspace_env(b)["COMPOSE_PROJECT_NAME"]


def test_hash_collision_and_busy_port_fall_back_to_next_block(gl_home, tmp_path, monkeypatch):
    a = _mk(tmp_path, "one", {})
    b = _mk(tmp_path, "two", {})
    c = _mk(tmp_path, "three", {})
    monkeypatch.setattr(web_env, "home_block", lambda _p: 7)
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    assert web_env.allocate(a)["block"] == 7
    rb = web_env.allocate(b)  # same hash as a sibling: the next block
    assert rb["block"] == 8 and rb["moved"] is True

    busy = {web_env.PORT_BASE + 9 * web_env.BLOCK + 2}  # an outside process holds block 9's db port
    monkeypatch.setattr(web_env, "_port_free", lambda p: p not in busy)
    assert web_env.allocate(c)["block"] == 10

    # verify_free: a's own port taken while its server is down → it moves; without it, the record stands
    busy.add(web_env.PORT_BASE + 7 * web_env.BLOCK)
    assert web_env.allocate(a)["block"] == 7
    moved = web_env.allocate(a, verify_free=True)
    assert moved["block"] == 11 and moved["ports"]["web"] == web_env.PORT_BASE + 110

    # a new port name extends the record in place without jumping blocks when ports are free
    ext = web_env.allocate(b, ["web", "api", "db", "cache"])
    assert ext["block"] == 8 and set(ext["ports"]) == {"web", "api", "db", "cache"}


def test_port_free_real_bind_and_block_exhaustion(gl_home, tmp_path, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        assert web_env._port_free(s.getsockname()[1]) is False
    monkeypatch.setattr(web_env, "_port_free", lambda _p: False)
    with pytest.raises(RuntimeError, match="no free port block"):
        web_env.allocate(_mk(tmp_path, "x", {}))


def test_render_placeholders():
    rec = {"ports": {"web": 20010, "api": 20011}, "compose_project": "gl-x", "slug": "x-1"}
    assert web_env.render("http://h:{port}/{api_port}/{project}/{slug}/{nope}/${HOME}", rec) == \
        "http://h:20010/20011/gl-x/x-1/{nope}/${HOME}"
    assert web_env.env_name("web") == "GREENLIGHT_PORT" and web_env.env_name("db") == "GREENLIGHT_DB_PORT"


# ---- .env.greenlight


def test_env_file_generation_never_touches_user_env(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "envy", {".env": "SECRET=keep\n", ".greenlight.json": json.dumps({"web": {
        "env": {"VITE_API_URL": "http://127.0.0.1:{api_port}", "BAD KEY": "x", "N": 3, "OBJ": {"no": 1}}}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    res = web_env.write_env_file(d)
    assert res["ok"] and res["written"]
    body = (d / ".env.greenlight").read_text()
    port = web_env.allocate(d)["ports"]["web"]
    assert body.startswith(web_env.ENV_MARKER + "\n")
    assert f"GREENLIGHT_PORT={port}\n" in body and f"PORT={port}\n" in body
    assert f"VITE_API_URL=http://127.0.0.1:{port + 1}\n" in body and "N=3\n" in body
    assert "BAD KEY" not in body and "OBJ" not in body
    assert (d / ".env").read_text() == "SECRET=keep\n"
    (d / ".env.greenlight").chmod(0o644)  # as earlier versions left it
    assert web_env.write_env_file(d)["written"]  # its own file regenerates
    assert (d / ".env.greenlight").stat().st_mode & 0o777 == 0o600  # it may hold a secret from web.env

    user = _mk(tmp_path, "mine", {".env.greenlight": "MY=1\n"})
    r2 = web_env.write_env_file(user)
    assert r2["ok"] is False and (user / ".env.greenlight").read_text() == "MY=1\n"
    assert web_env._env_quote("a b") == '"a b"' and web_env._env_quote("x:1/y") == "x:1/y"


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_env_file_is_git_excluded(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "repo", {"package.json": _pkg({"dev": "vite"})})
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    res = web_env.write_env_file(d)
    assert res["excluded"] is True
    st = subprocess.run(["git", "-C", str(d), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert ".env.greenlight" not in st
    web_env.write_env_file(d)
    exclude = (d / ".git" / "info" / "exclude").read_text()
    assert exclude.count("/.env.greenlight") == 1


# ---- Healthcheck


def test_probe_and_wait_healthy(server):
    assert web_env.probe(server + "/") == {"ok": True, "status": 200}
    assert web_env.probe(server + "/moved") == {"ok": True, "status": 302}  # 3xx is healthy; never followed
    assert web_env.probe(server + "/boom")["ok"] is False and web_env.probe(server + "/boom")["status"] == 500
    assert web_env.probe("file:///etc/passwd")["ok"] is False
    assert web_env.probe("http://127.0.0.1:1/")["status"] == 0

    h = web_env.wait_healthy(server + "/", timeout=5)
    assert h["ok"] and h["tries"] == 1

    naps: list[float] = []
    h = web_env.wait_healthy(server + "/boom", timeout=0, interval=0.01, sleep=naps.append)
    assert h["ok"] is False and h["error"] == "timeout" and h["status"] == 500

    seq = iter([True, True, False])
    h = web_env.wait_healthy("http://127.0.0.1:1/", timeout=60, interval=0, alive=lambda: next(seq), sleep=naps.append)
    assert h["ok"] is False and h["error"] == "server exited" and h["tries"] == 3


def test_a_probe_that_reads_its_own_request_back_keeps_waiting():
    """What a probe of a free port gets when the kernel connects it to itself: not a crash, just not healthy yet."""
    with socket.create_server(("127.0.0.1", 0)) as srv:
        def echo():
            conn, _ = srv.accept()
            with conn:
                conn.sendall(conn.recv(4096))

        thread = threading.Thread(target=echo, daemon=True)
        thread.start()
        got = web_env.probe(f"http://127.0.0.1:{srv.getsockname()[1]}/index.html")
        thread.join(5)
    assert got == {"ok": False, "status": 0, "error": "BadStatusLine"}


def test_a_timeout_says_what_is_wrong(monkeypatch):
    import dash

    timeout = {"ok": False, "status": 0, "secs": 20.0, "error": "timeout"}
    url = "http://127.0.0.1:4101/"
    monkeypatch.setattr(dash, "ports", lambda path: [(3000, "node")] if path == "/ws" else [])
    said = web_env.explain(timeout, "/ws", url)["error"]
    assert url in said and "listen on 3000 instead" in said and "$PORT" in said and "{port}" in said
    assert web_env.explain(timeout, "/quiet", url)["error"] == f"no healthy answer from {url} after 20 s"
    assert web_env.explain({**timeout, "status": 500}, "/ws", url)["error"].endswith("it answers HTTP 500")
    for other in ({"ok": True, "status": 200}, {"ok": False, "error": "server exited"}):
        assert web_env.explain(other, "/ws", url) == other

    def no_lsof(path):
        raise FileNotFoundError("lsof")

    monkeypatch.setattr(dash, "ports", no_lsof)
    assert "no healthy answer" in web_env.explain(timeout, "/ws", url)["error"]


def test_wait_healthy_succeeds_after_server_comes_up(monkeypatch):
    answers = iter([{"ok": False, "status": 0}, {"ok": False, "status": 503}, {"ok": True, "status": 200}])
    monkeypatch.setattr(web_env, "probe", lambda _u, timeout=3.0: next(answers))
    h = web_env.wait_healthy("http://x/", timeout=60, interval=0, sleep=lambda _s: None)
    assert h["ok"] and h["tries"] == 3


# ---- Dev-server lifecycle


def test_start_status_stop_via_pane(gl_home, tmp_path, monkeypatch, server):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "site", {"package.json": _pkg({"dev": "vite"}), "vite.config.js": "",
                               ".greenlight.json": json.dumps({"web": {"health_url": server + "/", "env": {"X": "{db_port}"}}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    calls: list[dict] = []
    alive = {"%9": True}

    def fake_split(**kw):
        calls.append(kw)
        return {"session": "mc-abcd1234", "pane_id": "%9", "cwd": kw["cwd"]}

    monkeypatch.setattr(pane, "split_pane", fake_split)
    monkeypatch.setattr(web_env, "_pane_alive", lambda pid: alive.get(pid, False))
    res = web_env.start(d, timeout=5)
    assert res["ok"] and res["health"]["ok"] and res["session"] == "mc-abcd1234"
    cmd = calls[0]["cmd"]
    port = res["ports"]["web"]
    assert cmd[0] == "env" and f"GREENLIGHT_PORT={port}" in cmd and f"PORT={port}" in cmd
    assert f"COMPOSE_PROJECT_NAME={web_env.compose_project(d)}" in cmd and f"X={port + 2}" in cmd
    assert cmd[-6:] == ["npm", "run", "dev", "--", "--port", str(port)] or cmd[-7:] == ["npm", "run", "dev", "--", "--port", str(port), "--strictPort"]
    assert calls[0]["wait"] is False and calls[0]["cwd"] == ios.canonical_ws_path(d)
    assert (d / ".env.greenlight").is_file()

    again = web_env.start(d, timeout=5)
    assert again["already_running"] is True and len(calls) == 1

    st = web_env.status(d)
    assert st["running"] and st["health"]["ok"] and st["session"] == "mc-abcd1234"

    killed: list[tuple] = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: killed.append(a) or "")
    out = web_env.stop(d)
    assert out["killed"] and ("kill-session", "-t", "=mc-abcd1234") in killed and out["compose_down"] is None
    assert web_env.load_envs()[ios.canonical_ws_path(d)]["session"] == ""


def test_start_failure_reports_log_tail_and_missing_command(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    none = _mk(tmp_path, "empty", {".greenlight.json": json.dumps({"web": {}})})
    assert web_env.start(none)["ok"] is False

    d = _mk(tmp_path, "crashy", {".greenlight.json": json.dumps({"web": {"start": ["node", "srv.js", "{port}"],
                                                                        "health_url": "http://127.0.0.1:1/"}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    monkeypatch.setattr(pane, "split_pane", lambda **kw: {"session": "mc-1", "pane_id": "%1", "cwd": kw["cwd"]})
    monkeypatch.setattr(pane, "capture_pane", lambda *_a, **_kw: {"text": "Error: EADDRINUSE"})
    monkeypatch.setattr(web_env, "_pane_alive", lambda _pid: False)
    res = web_env.start(d, timeout=5)
    assert res["ok"] is False and res["health"]["error"] == "server exited" and "EADDRINUSE" in res["log_tail"]


def test_stop_compose_stack_runs_down_under_project(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "stack", {"docker-compose.yml": "services: {}\n"})
    web_env.allocate(d)
    web_env.save_record(d, {"session": "mc-2", "pane_id": "%2"})
    runs: list[list[str]] = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    monkeypatch.setattr(web_env.shutil, "which", lambda t: "/usr/bin/docker" if t == "docker" else None)
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: runs.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))
    out = web_env.stop(d)
    assert out["compose_down"] is True
    assert runs[-1] == ["docker", "compose", "-f", "docker-compose.yml", "-p", web_env.compose_project(d), "down", "--remove-orphans"]


# ---- Evidence pack


def _driver_output(dest: Path, errors: bool) -> dict:
    shots = []
    for scheme in ("light", "dark"):
        for vp in ("desktop", "mobile"):
            p = dest / f"root-{scheme}-{vp}.png"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x89PNG\r\n\x1a\n")
            shots.append({"route": "/", "scheme": scheme, "viewport": vp, "url": "http://x/", "status": 200, "path": str(p)})
    out = {"ok": True, "shots": shots, "console_errors": [], "page_errors": [],
           "failed_requests": [{"route": "/", "scheme": "light", "viewport": "desktop", "url": "http://x/favicon.ico", "status": 404, "method": "GET"}]}
    if errors:
        out["console_errors"].append({"route": "/", "scheme": "dark", "viewport": "mobile", "text": "TypeError: x is undefined"})
        out["page_errors"].append({"route": "/", "scheme": "light", "viewport": "desktop", "text": "boom"})
        out["failed_requests"].append({"route": "/", "scheme": "light", "viewport": "desktop", "url": "http://x/api/me", "status": 500, "method": "GET"})
    return out


def _manage_fixture(d, server, monkeypatch):
    subprocess.run(["git", "init", "-q", str(d)], check=True)
    subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(d), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "fixture"], check=True)
    sha = subprocess.check_output(["git", "-C", str(d), "rev-parse", "HEAD"], text=True).strip()
    rec = web_env.allocate(d)
    web_env.save_record(d, {"ports": {**rec["ports"], "web": int(server.rsplit(":", 1)[1])},
                            "pane_id": "%42", "session": "test-fixture", "revision": sha, "start_source": "npm"})
    monkeypatch.setattr(web_env, "_pane_alive", lambda pid: pid == "%42")
    return sha


def test_snap_evidence_pack_is_verify_grade_and_greenlight_compatible(gl_home, tmp_path, monkeypatch, server):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "shop", {"package.json": _pkg({"dev": "vite"}),
                               ".greenlight.json": json.dumps({"web": {"health_url": server + "/", "routes": ["/"]}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    sha = _manage_fixture(d, server, monkeypatch)
    monkeypatch.setattr(ade_basement, "tmux", lambda *_args: str(os.getpid()))
    plans: list[dict] = []

    def fake_driver(plan, _root, timeout):
        plans.append(plan)
        return _driver_output(Path(plan["out_dir"]), errors=fake_driver.errors)

    fake_driver.errors = False
    monkeypatch.setattr(web_env, "run_driver", fake_driver)
    res = web_env.verify(d)
    assert res["ok"] is True, res
    assert res["started"] is False
    assert plans[0]["schemes"] == ["light", "dark"] and set(plans[0]["viewports"]) == {"desktop", "mobile"}
    assert Path(res["grade_file"]).parent == web_env.verify_web_dir(d)
    bundle = json.loads(Path(res["grade_file"]).read_text())
    assert bundle["revision_verified"] and bundle["sha"] == sha and bundle["web"]["source"] == "managed"
    assert bundle["tier"] == "web" and len(bundle["screenshots"]) == 4 and bundle["telemetry"]["failed_requests"] == 0  # favicon ignored
    assert {g["name"] for g in bundle["gates"]} == {"dev_server_health", "screenshots", "console_errors", "page_errors", "network_failures"}
    assert Path(bundle["evidence_html"]).is_file() and "root-dark-mobile.png" in Path(res["evidence"]).read_text()

    # verify_grade reads it: all gates green, explicit scores → pass
    graded = verify_grade.grade_bundle({**bundle, "scores": {k: 4.5 for k in verify_grade.DIM_KEYS}})
    assert graded["verdict"] == "pass" and graded["tier"] == "web" and graded["failed_gates"] == []
    assert verify_grade.normalize_gates(bundle["gates"]) == [{k: v for k, v in g.items()} for g in verify_grade.normalize_gates(bundle["gates"])]

    # errors → failed gates, defects, and greenlight.py verify --grade-file records a fail
    fake_driver.errors = True
    bad = web_env.snap(d, routes=["/"], schemes=["dark"], viewports=["mobile"])
    assert bad["ok"] is False and plans[-1]["schemes"] == ["dark"] and list(plans[-1]["viewports"]) == ["mobile"]
    assert any("TypeError" in x for x in bad["defects"]) and any("/api/me" in x for x in bad["defects"])
    failed = {g["name"] for g in bad["gates"] if not g["ok"]}
    assert failed == {"console_errors", "page_errors", "network_failures"}
    greenlight.verify_cli(["acme/shop", "7", "auto", "--sha", sha, "--grade-file", bad["grade_file"], "--evidence", bad["evidence"]])
    rec = json.loads((gl_home / "verify.json").read_text())["acme/shop#7"]
    assert rec["verdict"] == "fail" and rec["tier"] == "web" and "console_errors" in rec["grade"]["failed_gates"]
    assert rec["evidence"] == bad["evidence"] and len(rec["screenshots"]) == 4 and rec["telemetry"]["console_errors"] == 1


def test_snap_without_playwright_or_server_is_unproven(gl_home, tmp_path, monkeypatch, server):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "nopw", {".greenlight.json": json.dumps({"web": {"health_url": server + "/"}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    monkeypatch.setattr(web_env.shutil, "which", lambda _t: None)
    res = web_env.snap(d)
    assert res["ok"] is False and res["unproven"] and "node is not installed" in res["unproven"][0]
    bundle = json.loads(Path(res["grade_file"]).read_text())
    assert [g["name"] for g in bundle["gates"]] == ["dev_server_health"] and bundle["gates"][0]["ok"]
    graded = verify_grade.grade_bundle({**bundle, "scores": {k: 5 for k in verify_grade.DIM_KEYS}})
    assert graded["verdict"] == "uncertain"  # an unproven gap blocks automerge

    down = _mk(tmp_path, "down", {".greenlight.json": json.dumps({"web": {"health_url": "http://127.0.0.1:1/"}})})
    trust.allow(str(down))  # approve fixture repo config (web is now trust-gated)
    res = web_env.snap(down)
    assert res["ok"] is False and res["gates"][0] == {**res["gates"][0], "name": "dev_server_health", "ok": False}
    assert verify_grade.evaluate_grade(gates=res["gates"])["verdict"] == "fail"


def test_run_driver_missing_pieces(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env.shutil, "which", lambda _t: None)
    assert web_env.run_driver({}, tmp_path, 5) == {"ok": False, "missing": "node"}
    monkeypatch.setattr(web_env.shutil, "which", lambda _t: "/usr/bin/node")
    monkeypatch.setattr(ios, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 0, '{"ok": false, "missing": "playwright"}\n', ""))
    assert web_env.run_driver({"x": 1}, tmp_path, 5) == {"ok": False, "missing": "playwright"}
    monkeypatch.setattr(ios, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 124, "", "timed out"))
    assert web_env.run_driver({}, tmp_path, 5)["error"] == "driver timed out"
    monkeypatch.setattr(ios, "_run", lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "garbage", "SyntaxError"))
    assert web_env.run_driver({}, tmp_path, 5) == {"ok": False, "error": "SyntaxError"}


def _playwright_ready() -> bool:
    if not shutil.which("node"):
        return False
    p = subprocess.run(["node", "-e", "require.resolve('playwright-core')"], capture_output=True,
                       env={**os.environ, "NODE_PATH": web_env._node_path(Path.cwd())})
    return p.returncode == 0 and bool(web_env._browser_path())


@pytest.mark.skipif(not _playwright_ready(), reason="needs node + playwright-core + a Chromium")
def test_aborted_navigation_keeps_document_status_with_or_without_history(gl_home, tmp_path, server):
    routes = ["/stay", "/control", "/via-redirect"]
    project = _mk(tmp_path, "abort", {".greenlight.json": json.dumps({"web": {"settle_ms": 800}})})
    trust.allow(str(project))  # approve fixture repo config (web is now trust-gated)
    res = web_env.snap(project, routes=routes, base_url=server, viewports=["desktop"], schemes=["light"])
    web = json.loads(Path(res["grade_file"]).read_text())["web"]
    assert {e["route"] for e in web["failed_requests"] if e["url"] == server + "/nothing"} == {"/stay", "/control"}
    assert any(e["route"] == "/via-redirect" and e["url"] == server + "/slow" for e in web["failed_requests"])
    assert any(g["name"] == "network_failures" and not g["ok"] for g in res["gates"])
    assert {s["route"] for s in web["shots"]} == set(routes)
    for shot in web["shots"]:
        assert shot["url"] == server + shot["route"] and Path(shot["path"]).is_file()
        assert shot["status"] == 200


@pytest.mark.skipif(not _playwright_ready(), reason="needs node + playwright-core + a Chromium")
def test_real_driver_captures_shots_and_errors(gl_home, tmp_path, monkeypatch, server):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "real", {".greenlight.json": json.dumps({"web": {"health_url": server + "/", "routes": ["/", "/boom"]}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    res = web_env.snap(d, viewports=["desktop"], schemes=["light"])
    shots = json.loads(Path(res["grade_file"]).read_text())["web"]["shots"]
    assert len(shots) == 2 and Path(next(s["path"] for s in shots if s["route"] == "/")).stat().st_size > 100
    assert any(g["name"] == "network_failures" and not g["ok"] for g in res["gates"])  # /boom answered 500


def test_verify_starts_snaps_and_stops(gl_home, tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(web_env, "status", lambda _p: calls.append("status") or {"health": {"ok": False}})
    monkeypatch.setattr(web_env, "start", lambda _p: calls.append("start") or {"ok": True})
    monkeypatch.setattr(web_env, "snap", lambda _p, **_kw: calls.append("snap") or {"ok": True})
    monkeypatch.setattr(web_env, "stop", lambda _p: calls.append("stop") or {"killed": True})
    assert web_env.verify(tmp_path)["started"] is True and calls == ["status", "start", "snap", "stop"]
    calls.clear()
    web_env.verify(tmp_path, keep=True)
    assert calls == ["status", "start", "snap"]
    calls.clear()
    monkeypatch.setattr(web_env, "start", lambda _p: calls.append("start") or {"ok": False})
    assert web_env.verify(tmp_path)["ok"] is False and calls == ["status", "start", "snap", "stop"]


# ---- Cleanup & Basement wiring


def test_cleanup_releases_ports_and_generated_env(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "gone", {"package.json": _pkg({"dev": "vite"})})
    web_env.write_env_file(d)
    web_env.save_record(d, {"session": "mc-3", "pane_id": "%3"})
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    res = web_env.cleanup_workspace(d)
    assert res["had_record"] and res["stopped"] and res["removed_env_file"] and set(res["released"]) == {"web", "api", "db"}
    assert ios.canonical_ws_path(d) not in web_env.load_envs() and not (d / ".env.greenlight").exists()

    keep = _mk(tmp_path, "keep", {".env.greenlight": "MINE=1\n"})
    assert web_env.cleanup_workspace(keep)["removed_env_file"] is False and (keep / ".env.greenlight").exists()

    web_env.allocate(tmp_path / "vanished")
    assert ios.canonical_ws_path(tmp_path / "vanished") in web_env.prune_orphans()["removed_records"]


def test_basement_launch_injects_and_remove_releases(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "agentws", {"package.json": _pkg({"dev": "vite"})})
    tmux_calls: list[tuple] = []
    monkeypatch.setattr(ade_basement, "outside", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: tmux_calls.append(args) or "%2")
    ade_basement.launch(str(d), "claude", "check")
    new_sess = next(c for c in tmux_calls if c and c[0] == "new-session")
    port = web_env.allocate(d)["ports"]["web"]
    assert f"GREENLIGHT_PORT={port}" in new_sess and f"COMPOSE_PROJECT_NAME={web_env.compose_project(d)}" in new_sess

    ws = {"id": str(d), "path": str(d), "repoId": str(tmp_path), "isMainWorktree": False}
    monkeypatch.setattr(ade_basement, "worktrees", lambda: [ws])
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement.ade_common, "set_goal", lambda *_a: None)
    ade_basement.remove(str(d))
    assert ios.canonical_ws_path(d) not in web_env.load_envs()


def test_cli_env_inspect_and_errors(gl_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "cli", {"package.json": _pkg({"dev": "vite"})})
    assert web_env.main(["env", str(d)]) == 0
    out = capsys.readouterr().out
    assert "export GREENLIGHT_PORT=" in out and "export COMPOSE_PROJECT_NAME=gl-cli-" in out
    assert web_env.main(["env", str(d), "--json", "--write"]) == 0
    js = json.loads(capsys.readouterr().out)
    assert js["ok"] and js["env_file"]["written"] and "GREENLIGHT_DB_PORT" in js["env"]
    assert web_env.main(["inspect", str(d), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["frameworks"] == []
    monkeypatch.setattr(web_env, "_port_free", lambda _p: False)
    assert web_env.main(["env", str(_mk(tmp_path, "full", {})), "--json"]) == 1
    assert "no free port block" in json.loads(capsys.readouterr().out)["error"]
    assert web_env.main(["cleanup", "--prune", "--json"]) == 0


def test_lifecycle_web_md_and_dash_thumbs(gl_home, tmp_path):
    doc = greenlight.lifecycle_doc("acme/web")
    assert doc["source"] == "bundled"
    assert any(s["key"] == "verified" for s in doc["stages"])
    assert "web_env.py" in doc["rules"] and "web_env.py verify" in doc["checklist"]
    md = greenlight.lifecycle_md("web", doc)
    assert "## Rules" in md and "## Checklist" in md

    ws = _mk(tmp_path, "thumbws", {"package.json": _pkg({"dev": "vite"})})
    shot = web_env.verify_web_dir(ws) / "root-dark-desktop.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(b"\x89PNG\r\n\x1a\n")
    thumbs = dash._verify_thumbs(str(ws))
    assert any(t["label"] == "root-dark-desktop" for t in thumbs)


def test_serve_script_main_checkout_config_and_route_ssrf_guard(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    srv = _mk(tmp_path, "vue-legacy", {"package.json": _pkg({"serve": "vue-cli-service serve"})})
    si = web_env.inspect_project(srv)
    assert si["is_web"] and si["start"] == ["npm", "run", "serve"] and si["start_source"] == "package.json:serve"

    main = _mk(tmp_path, "main-repo", {".greenlight.json": json.dumps({"web": {"start": "python3 app.py"}})})
    wt = _mk(tmp_path, "wt-repo", {})
    monkeypatch.setattr(ios, "_git_main_checkout", lambda p: main if Path(p).resolve() == wt.resolve() else None)
    assert web_env.is_web_project(wt) is True
    assert "GREENLIGHT_PORT" in web_env.workspace_env(wt)

    ssrf = _mk(tmp_path, "ssrf", {".greenlight.json": json.dumps({"web": {
        "routes": ["//evil.com/phish", "/ok", "https://evil.com"], "settle_ms": "nope",
        "ignore": ["[unclosed", r"benign-noise"], "env": {"KEEP": "yes", "FLAG": True}}})})
    trust.allow(str(ssrf))  # approve fixture repo config (web is now trust-gated)
    info = web_env.inspect_project(ssrf)
    assert info["routes"] == ["/ok"]
    assert web_env._settle_ms(info["config"]) == 500
    rec = web_env.allocate(ssrf)
    assert web_env._config_env(info["config"], rec) == {"KEEP": "yes"}
    filtered = web_env._filter_noise({"console_errors": [{"text": "benign-noise"}, {"text": "real"}]}, info["config"]["ignore"])
    assert [e["text"] for e in filtered["console_errors"]] == ["real"]


def test_start_rc_file_exit_detection_and_user_owned_env_file(gl_home, tmp_path, monkeypatch, server):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "crasher", {
        ".env.greenlight": "USER_OWNED=1\n",
        ".greenlight.json": json.dumps({"web": {
            "start": ["node", "srv.js"], "health_url": "http://127.0.0.1:1/",
            "env": {"CUSTOM_API": "http://127.0.0.1:{api_port}"}}}),
    })
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    seen_cmd: list[list[str]] = []
    seen_rc: list[Path] = []
    killed: list[tuple] = []

    def fake_split(**kw):
        seen_cmd.append(kw["cmd"])
        rc = Path(kw["rc_file"])
        seen_rc.append(rc)
        rc.parent.mkdir(parents=True, exist_ok=True)
        rc.write_text("1\n")  # server exited while pane stays open in fallback shell
        return {"session": "mc-c1", "pane_id": "%7", "cwd": kw["cwd"]}

    monkeypatch.setattr(pane, "split_pane", fake_split)
    monkeypatch.setattr(pane, "capture_pane", lambda *_a, **_kw: {"text": "Fatal: bad port"})
    monkeypatch.setattr(web_env, "_pane_alive", lambda _pid: True)
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: killed.append(a) or "")

    res = web_env.start(d, timeout=30)
    assert res["ok"] is False and res["health"]["error"] == "server exited" and res["health"]["exit_code"] == 1
    assert "Fatal: bad port" in res["log_tail"]
    # User's .env.greenlight was untouched, yet web.env was still passed to the server!
    assert (d / ".env.greenlight").read_text() == "USER_OWNED=1\n"
    assert any(x.startswith("CUSTOM_API=http://127.0.0.1:") for x in seen_cmd[0])
    # status() sees running=False because rc_file exists even though the shell pane is still alive
    assert web_env.status(d)["running"] is False

    # A second start() kills the leftover shell session and launches fresh
    def healthy_split(**kw):
        return {"session": "mc-c2", "pane_id": "%8", "cwd": kw["cwd"]}

    (d / ".greenlight.json").write_text(json.dumps({"web": {"start": ["node", "srv.js"], "health_url": server + "/"}}))
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    monkeypatch.setattr(pane, "split_pane", healthy_split)
    ok_res = web_env.start(d, timeout=5)
    assert ok_res["ok"] is True and ok_res["session"] == "mc-c2"
    assert ("kill-session", "-t", "=mc-c1") in killed

    # already_running with unhealthy endpoint reports ok=False
    (d / ".greenlight.json").write_text(json.dumps({"web": {"start": ["node", "srv.js"], "health_url": server + "/boom"}}))
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    unhealthy = web_env.start(d, timeout=0)
    assert unhealthy["already_running"] is True and unhealthy["ok"] is False


def test_compose_down_after_worktree_deleted_and_prune_stops_orphans(gl_home, tmp_path, monkeypatch):
    monkeypatch.setattr(web_env, "_port_free", lambda _p: True)
    d = _mk(tmp_path, "gone-stack", {"compose.yaml": "services: {}\n"})
    rec = web_env.allocate(d)
    proj = rec["compose_project"]
    web_env.save_record(d, {"session": "mc-9", "pane_id": "%9", "start_source": "compose"})
    shutil.rmtree(d)  # simulate worktrunk.remove / orca worktree rm deleting dir BEFORE cleanup_workspace

    runs: list[list[str]] = []
    killed: list[tuple] = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: killed.append(a) or "")
    monkeypatch.setattr(web_env.shutil, "which", lambda t: "/usr/bin/docker" if t == "docker" else None)
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: runs.append(argv) or subprocess.CompletedProcess(argv, 0, "", ""))

    cln = web_env.cleanup_workspace(d)
    assert cln["stopped"] is True and ("kill-session", "-t", "=mc-9") in killed
    assert runs[-1] == ["docker", "compose", "-p", proj, "down", "--remove-orphans"]

    # prune_orphans also tears down lingering compose projects for vanished worktrees
    d2 = _mk(tmp_path, "vanished-stack", {"compose.yaml": "services: {}\n"})
    proj2 = web_env.allocate(d2)["compose_project"]
    shutil.rmtree(d2)
    pruned = web_env.prune_orphans()
    assert ios.canonical_ws_path(d2) in pruned["removed_records"]
    assert ["docker", "compose", "-p", proj2, "down", "--remove-orphans"] in runs


def test_verify_stops_started_server_even_when_snap_raises(gl_home, tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(web_env, "status", lambda _p: {"health": {"ok": False}})
    monkeypatch.setattr(web_env, "start", lambda _p: calls.append("start") or {"ok": True})
    monkeypatch.setattr(web_env, "snap", lambda _p, **_kw: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(web_env, "stop", lambda _p: calls.append("stop") or {"killed": True})
    with pytest.raises(RuntimeError, match="boom"):
        web_env.verify(tmp_path)
    assert calls == ["start", "stop"]


def test_doctor_and_pane_rc_file_wrapper(gl_home, tmp_path, monkeypatch, capsys):
    d = _mk(tmp_path, "doc", {"compose.yaml": "services: {}\n"})
    monkeypatch.setattr(web_env.shutil, "which", lambda t: "/usr/bin/" + t if t in ("node", "tmux") else None)
    monkeypatch.setattr(web_env, "_playwright_available", lambda _r: True)
    monkeypatch.setattr(web_env, "_browser_path", lambda: "/opt/chrome")
    res = web_env.doctor(d)
    by_name = {c["name"]: c for c in res["checks"]}
    assert by_name["node"]["ok"] and by_name["playwright"]["ok"] and by_name["browser"]["ok"] and by_name["tmux"]["ok"]
    assert by_name["docker"]["ok"] is False and res["ok"] is False  # compose file needs docker
    assert web_env.main(["doctor", str(d), "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # pane.split_pane(..., rc_file=...) wraps the command with atomic rc write
    tmux_cmds: list[tuple] = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: tmux_cmds.append(args) or "%4")
    rc_out = tmp_path / "run.rc"
    pane.split_pane(cwd=str(d), cmd=["echo", "hi"], wait=False, rc_file=rc_out)
    new_sess = next(c for c in tmux_cmds if c and c[0] == "new-session")
    assert any(str(rc_out) in arg and "rc=$?" in arg for arg in new_sess)


@pytest.mark.skipif(not _playwright_ready(), reason="needs node + playwright-core + a Chromium")
def test_real_driver_dedupes_colliding_route_names_and_blocks_cross_origin(gl_home, tmp_path, server):
    plan = {
        "base_url": server + "/", "routes": ["/a/b", "/a-b", "//evil.invalid/phish", "/leave", "/away", "/home", "/client", "/history"],
        "out_dir": str(tmp_path / "shots"), "schemes": ["light"],
        "viewports": {"desktop": web_env.VIEWPORTS["desktop"]},
        "settle_ms": 500, "timeout_ms": 15000, "executable": web_env._browser_path(),
    }
    drv = web_env.run_driver(plan, tmp_path, timeout=60)
    assert drv["ok"] is True
    leave, away, home, client, history = drv["shots"][-5:]
    assert leave["status"] == 200 and not leave["path"] and "origin" in leave["error"]
    assert history["url"] == server + "/history" and history["status"] == 200 and Path(history["path"]).is_file()
    assert client["url"] == server + "/missing" and client["status"] == 404
    assert away["status"] == 200 and not away["path"] and "origin" in away["error"]
    assert home["url"] == server + "/" and Path(home["path"]).is_file()
    paths = [s["path"] for s in drv["shots"][:3] if s.get("path")]
    # /a/b and /a-b must not overwrite one another. Include navigation and capture errors on failure.
    assert len(paths) == 2 and len(set(paths)) == 2, drv["shots"]
    evil = next(s for s in drv["shots"] if s["route"] == "//evil.invalid/phish")
    assert evil["path"] == "" and "origin" in evil["error"]



def test_verify_rejects_an_unrelated_healthy_listener(gl_home, tmp_path, monkeypatch, server):
    d = _mk(tmp_path, "collision", {".greenlight.json": json.dumps({"web": {"health_url": server + "/"}})})
    trust.allow(str(d))  # approve fixture repo config (web is now trust-gated)
    _manage_fixture(d, server, monkeypatch)
    monkeypatch.setattr(ade_basement, "tmux", lambda *_args: "99999999")

    def capture(plan, *_args, **_kwargs):
        return _driver_output(Path(plan["out_dir"]), errors=False)

    monkeypatch.setattr(web_env, "run_driver", capture)
    assert web_env.status(d)["running"] and web_env.status(d)["health"]["ok"]
    managed = web_env.verify(d)
    assert not managed["ok"] and not managed["screenshots"] and not managed["started"]
    assert "does not own" in managed["unproven"][0]

    monkeypatch.setattr(web_env, "_pane_alive", lambda _pid: False)
    assert not web_env.status(d)["running"] and web_env.status(d)["health"]["ok"]
    stopped = web_env.verify(d)
    assert not stopped["ok"] and not stopped["screenshots"] and "no start command" in stopped["start"]["error"]

    external = web_env.verify(d, base_url=server)
    assert external["ok"] and external["screenshots"] and not external["started"]
    bundle = json.loads(Path(external["grade_file"]).read_text())
    assert bundle["web"]["source"] == "external" and bundle["web"]["run_target"] == server
    assert bundle["revision_verified"] is False and "sha" not in bundle


def test_a_pane_owns_its_port_only_when_no_other_process_listens_on_it(monkeypatch):
    """Two processes can share a port on different addresses, and then a screenshot could come from either."""
    listening = ["p11", "cnode", "n127.0.0.1:20091"]
    monkeypatch.setattr(ade_basement, "tmux", lambda *_args: "10")
    monkeypatch.setattr(ios, "_run", lambda argv, **_kw: subprocess.CompletedProcess(
        argv, 0, "10 1\n11 10\n99 1\n" if argv[0] == "ps" else "\n".join(listening), ""))
    assert web_env._pane_listens("%1", 20091)
    listening += ["p99", "cother", "n[::1]:20091"]
    assert not web_env._pane_listens("%1", 20091)


@pytest.mark.parametrize("format_lines", [False, True])
def test_managed_compose_requires_the_project_to_publish_its_port(tmp_path, monkeypatch, format_lines):
    raw = {"State": "running", "Publishers": [{"PublishedPort": 20091, "Protocol": "tcp", "URL": "0.0.0.0"}]}
    data = json.dumps(raw if format_lines else [raw])
    commands = []

    def run(argv, **_kw):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, data, "")

    monkeypatch.setattr(ios, "_run", run)
    monkeypatch.setattr(web_env, "_pane_alive", lambda _pid: True)
    rec = {"pane_id": "%1", "compose_project": "fixture", "compose_file": "compose.yml", "start_source": "compose",
           "ports": {"web": 20091, "storybook": 20092}}
    assert web_env._managed_listener(str(tmp_path), rec, "http://127.0.0.1:20091/")
    assert not web_env._managed_listener(str(tmp_path), rec, "http://127.0.0.1:20092/")
    assert commands == [["docker", "compose", "-f", "compose.yml", "-p", "fixture", "ps", "--format", "json"]] * 2
