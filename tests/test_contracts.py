"""Cross-layer contract tests between Swift, HTML/JS, and Python backends."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from conftest import ROOT

import check_safety
import dash
import diag


def _swift_source() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in check_safety.swift_files(ROOT))


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _skip_js_non_code(text: str, i: int) -> int | None:
    """If a JS comment or string/template literal starts at `i`, return the index right after it."""
    n = len(text)
    if text.startswith("//", i):
        nl = text.find("\n", i)
        return n if nl == -1 else nl + 1
    if text.startswith("/*", i):
        end = text.find("*/", i + 2)
        return n if end == -1 else end + 2
    ch = text[i]
    if ch in ('"', "'"):
        i += 1
        while i < n and text[i] != ch:
            i += 2 if text[i] == "\\" else 1
        return min(n, i + 1)
    if ch == "`":
        i += 1
        tdepth = 0
        while i < n:
            if text[i] == "\\":
                i += 2
            elif text[i] == "`" and tdepth == 0:
                return i + 1
            elif text.startswith("${", i):
                tdepth += 1
                i += 2
            elif tdepth > 0 and text[i] == "{":
                tdepth += 1
                i += 1
            elif tdepth > 0 and text[i] == "}":
                tdepth -= 1
                i += 1
            else:
                i += 1
        return n
    return None


def _exported_js_methods(html_path: Path, namespace: str) -> set[str]:
    """Extract only top-level property names attached to `window.<namespace> = { ... }` in an HTML page."""
    text = html_path.read_text(encoding="utf-8")
    m = re.search(rf"\bwindow\.{re.escape(namespace)}\s*=\s*\{{", text)
    assert m, f"Could not find window.{namespace} export object in {html_path.name}"
    i, n = m.end(), len(text)
    depth, expect_key = 1, True
    methods: set[str] = set()
    ident_re = re.compile(r"[A-Za-z_$][\w$]*")
    while i < n and depth > 0:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        skipped = _skip_js_non_code(text, i)
        if skipped is not None:
            i = skipped
            continue
        if ch in "{([":
            depth += 1
            i += 1
            continue
        if ch in "})]":
            depth -= 1
            i += 1
            continue
        if depth == 1:
            if ch == ",":
                expect_key = True
                i += 1
                continue
            if expect_key:
                km = ident_re.match(text, i)
                if km:
                    name = km.group(0)
                    i = km.end()
                    j = i
                    while j < n and text[j].isspace():
                        j += 1
                    if name in ("get", "set", "async") and j < n:
                        km2 = ident_re.match(text, j)
                        if km2:
                            name = km2.group(0)
                            i = km2.end()
                    methods.add(name)
                    expect_key = False
                    continue
        i += 1
    assert depth == 0, f"Unbalanced braces in window.{namespace} of {html_path.name}"
    # Also catch `window.<ns>.<name> =` direct assignments
    methods.update(re.findall(rf"\b(?:window\.)?{re.escape(namespace)}\.([A-Za-z_$][\w$]*)\s*=", text))
    return methods


def _swift_bridge_calls(swift: str, ns: str) -> set[str]:
    """Collect `<ns>.<method>` (and `<ns>?.<method>`) targets invoked across Swift bridge helpers."""
    called: set[str] = set()
    method_re = re.compile(rf"\b{ns}\??\.([A-Za-z_$][\w$]*)")
    for m in re.finditer(r"\b(?:callJS|callJSRawJSON|broadcastJS|broadcastRawJSON)\(", swift):
        arg_text, _ = check_safety._extract_swift_call_arg(swift, m.end() - 1)
        for lit in re.findall(r'"([^"]*)"', arg_text):
            called.update(method_re.findall(lit))
    # Also catch named bridge vars (e.g. `let fn = cond ? "window.mc && mc.logextras" : "window.mc && mc.logshared"`)
    for lit in re.findall(rf'"window\.{ns}\s*&&\s*{ns}\.([A-Za-z_$][\w$]*)"', swift):
        called.add(lit)
    if ns == "stage":  # voice mode's js/put helpers and stage protocol commands call stage.<method> by name
        called.update(re.findall(r'"stage\.([A-Za-z_$][\w$]*)"', swift))
    return called


def test_swift_to_js_bridge_exports_exist():
    """Every `callJS` / `callJSRawJSON` invoking `<ns>.<method>` in Swift must exist on window.<ns> in its HTML page."""
    swift = _swift_source()
    bridges = {
        "mc": _exported_js_methods(ROOT / "app" / "dashboard.html", "mc"),
        "term": _exported_js_methods(ROOT / "app" / "terminal.html", "term"),
        "stage": _exported_js_methods(ROOT / "app" / "stage.html", "stage"),
    }
    for ns, exported in bridges.items():
        called = _swift_bridge_calls(swift, ns)
        assert called, f"Expected Swift bridge invocations for {ns}"
        missing = called - exported
        assert not missing, f"Swift bridge invokes missing {ns}.<method> not exported in HTML: {sorted(missing)}"
    # Spot-check dynamic/ternary/arrow bridge targets that simple prefix regexes miss
    assert {"logextras", "logshared", "asked", "answered"} <= _swift_bridge_calls(swift, "mc")
    assert {"bootstrap", "isRestored", "ws", "showPane"} <= _swift_bridge_calls(swift, "term")
    assert {"wait", "hold", "chart", "html"} <= _swift_bridge_calls(swift, "stage")
    # Parser extracts only real top-level exports, never nested JS keywords or prose inside method bodies
    for ns, exported in bridges.items():
        assert not (exported & {"if", "return", "const", "let", "for", "while", "true", "false"}), (ns, exported)


def _posted_js_commands(html_path: Path) -> set[str]:
    """Extract literal `cmd` names from `post({cmd: ...})` and `webkit.messageHandlers.*.postMessage({cmd: ...})`."""
    text = html_path.read_text(encoding="utf-8")
    return set(
        re.findall(
            r"""(?:\bpost|webkit\.messageHandlers\.[A-Za-z0-9_]+\.postMessage)\s*\(\s*\{[^}]*?\bcmd\s*:\s*["']([A-Za-z0-9_]+)["']""",
            text,
            re.S,
        )
    )


def _swift_command_enum_cases(bridge_src: str, enum_name: str) -> tuple[set[str], set[str]]:
    """Return `(enum_cases, decode_cases)` for a typed inbound command enum in BridgeContract.swift."""
    m = re.search(rf"\benum\s+{enum_name}\s*\{{", bridge_src)
    assert m, f"Could not find enum {enum_name} in BridgeContract.swift"
    block = check_safety._extract_brace_block(bridge_src, m.end() - 1)
    m_dec = re.search(r"\bstatic\s+func\s+decode\b[^{]*\{", block)
    assert m_dec, f"Could not find static func decode in {enum_name}"
    header = block[: m_dec.start()]
    decode_body = check_safety._extract_brace_block(block, m_dec.end() - 1)
    enum_cases = set(re.findall(r"^\s*case\s+`?([A-Za-z0-9_]+)`?", header, re.M))
    decode_cases = set(re.findall(r'\bcase\s+"([A-Za-z0-9_]+)"\s*:', decode_body))
    return enum_cases, decode_cases


def test_js_to_swift_bridge_commands_exist():
    """Every literal `cmd` posted from dashboard.html / terminal.html must have a typed case in BridgeContract.swift."""
    bridge_src = _read("app/Sources/BridgeContract.swift")
    for rel, enum_name in (
        ("app/dashboard.html", "DashboardCommand"),
        ("app/terminal.html", "TerminalCommand"),
    ):
        posted = _posted_js_commands(ROOT / rel)
        assert posted, f"Expected JS -> Swift post({{cmd: ...}}) calls in {rel}"
        enum_cases, decode_cases = _swift_command_enum_cases(bridge_src, enum_name)
        assert enum_cases == decode_cases, (
            f"{enum_name} enum cases and decode() branches drifted: "
            f"enum-only={sorted(enum_cases - decode_cases)}, decode-only={sorted(decode_cases - enum_cases)}"
        )
        missing = posted - enum_cases
        assert not missing, f"{rel} posts cmd(s) missing from {enum_name}: {sorted(missing)}"

    app_src = _read("app/Sources/App.swift")
    assert "WeakScriptMessageProxy(self)" in app_src
    assert "userContentController.add(self," not in app_src


def _swift_code_only(text: str, literals: list[str] | None = None) -> str:
    """Swift source with `//` and (nested) `/* */` comments dropped and each string literal (interpolations included)
    reduced to `""`, so a `reload()`, `}` or `//` inside either can't be read as code. The line count is kept.
    Each literal it reduced is appended to `literals` when given."""
    out, i, n = [], 0, len(text)
    while i < n:
        end = check_safety._skip_swift_string(text, i)
        if end is not None:
            if literals is not None:
                literals.append(text[i:end])
            out.append('""' + "\n" * text.count("\n", i, end))
            i = end
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j == -1 else j
        elif text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            out.append(" " + "\n" * text.count("\n", i, j))
            i = j
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


# Recovering a crashed page: reload it, or load it again (`loadFileURL` for the bundled pages, `load(URLRequest…)` for
# an http(s) one, `loadHTMLString`). A bare `load(` isn't enough: `cache.load()` doesn't touch the web view. It's a
# text heuristic that leans toward failing: a request held in a variable has to be loaded as `load(URLRequest…)`.
_RECOVERS_PAGE = re.compile(r"\b(?:reload(?:FromOrigin)?|loadFileURL|loadHTMLString)\(|\bload\(\s*URLRequest\b")


def _terminate_handlers_without_reload(swift: str) -> list[str]:
    """Bodies of `webViewWebContentProcessDidTerminate` implementations that never reload or re-load the page.
    The source is reduced to code once, from its start, so a commented-out or quoted `func` isn't an implementation
    and a `reload()` or `}` in a comment or string neither passes nor cuts short the body."""
    code = _swift_code_only(swift)
    bad = []
    for m in re.finditer(r"\bfunc\s+`?webViewWebContentProcessDidTerminate\b`?[^{]*\{", code):
        body = check_safety._extract_brace_block(code, m.end() - 1)
        if not _RECOVERS_PAGE.search(body):
            bad.append(body)
    return bad


def test_webcontent_terminate_handlers_reload():
    """Implementing webViewWebContentProcessDidTerminate turns off WebKit's auto-reload of a crashed page, so any
    implementation must reload it itself (or the dashboard/terminal stays blank until relaunch)."""
    assert _terminate_handlers_without_reload(_swift_source()) == []
    no_reload = "func webViewWebContentProcessDidTerminate(_ w: WKWebView) { (w as? CenterWeb)?.resetLeaving() }"
    reloads = "func webViewWebContentProcessDidTerminate(_ w: WKWebView) {\n    (w as? CenterWeb)?.resetLeaving()\n    w.reload()\n}"
    assert len(_terminate_handlers_without_reload(no_reload)) == 1
    assert _terminate_handlers_without_reload(reloads) == []
    head = "func webViewWebContentProcessDidTerminate(_ w: WKWebView) {\n"
    # a reload only in a comment (line, block or nested block) doesn't count
    for fake in ("    // TODO w.reload()\n", "    /* w.reload() */\n", "    /* a /* w.reload() */ b */\n"):
        assert len(_terminate_handlers_without_reload(head + fake + "}\nfunc other() { w.reload() }")) == 1, fake
    # a `}` or a stray quote in a comment doesn't cut the body short or run it into later code
    assert _terminate_handlers_without_reload(head + '    // close } here, say "hi\n    w.reload()\n}') == []
    assert len(_terminate_handlers_without_reload(head + '    // say "hi\n}\nfunc other() { w.reload() }')) == 1
    # re-loading the page's file or HTML recovers it too; a `//` inside a string isn't a comment
    assert _terminate_handlers_without_reload(head + "    w.loadFileURL(u, allowingReadAccessTo: d)\n}") == []
    assert _terminate_handlers_without_reload(head + '    w.load(URLRequest(url: URL(string: "http://x/}")!))\n}') == []
    # a commented-out (line or block) or quoted implementation is not an implementation
    assert _terminate_handlers_without_reload("// " + head + "}") == []
    assert _terminate_handlers_without_reload("/*\n" + head + "}\n*/") == []
    assert _terminate_handlers_without_reload('let s = """\n' + head + '}\n"""') == []
    # a `/` earlier on the line, an attribute, or a backticked name doesn't hide a real handler
    for pre in ("/* x */ ", "let a = 1 / 2; ", 'let u = "http://x"; ', "@objc "):
        assert len(_terminate_handlers_without_reload(pre + head + "}")) == 1, pre
    ticked = head.replace("webViewWebContentProcessDidTerminate", "`webViewWebContentProcessDidTerminate`")
    assert len(_terminate_handlers_without_reload(ticked + "}")) == 1
    # loading something other than the page, or naming reload() in a string, doesn't recover it
    for fake in ("    cache.load()\n", "    NSImage.load(x)\n", '    NSLog("not calling reload()")\n'):
        assert len(_terminate_handlers_without_reload(head + fake + "}")) == 1, fake
    assert _terminate_handlers_without_reload(head + "    w.loadHTMLString(html, baseURL: nil)\n}") == []
    # a block comment or a multi-line string keeps its newlines
    assert _swift_code_only("a /* x\ny */ b") == "a  \n b"
    assert _swift_code_only('a """\nx\n""" b') == 'a ""\n\n b'
    # a string inside an interpolation (a `#` that looks like a raw-string opener, a `/*`, a quoted brace) doesn't
    # knock the lexer out of step: a later handler is still seen, and a body still ends at its own `}`
    for pre in ('let s = "[\\(String(repeating: "#", count: f))]"\n', 'let s = "\\(a ?? "/*")"\n'):
        assert len(_terminate_handlers_without_reload(pre + head + '}\nlet z = "q"#\n')) == 1, pre
    quoted_open = head + '    NSLog("\\(x ? "{" : "")")\n}\nfunc other() { w.reload() }'
    assert len(_terminate_handlers_without_reload(quoted_open)) == 1
    assert _terminate_handlers_without_reload(head + '    NSLog("\\(x ? "}" : "")")\n    w.reload()\n}') == []
    assert len(_terminate_handlers_without_reload(head + '    NSLog("\\(x ? "reload()" : "")")\n}')) == 1
    # the real sources lex in step: no one-line literal runs across a newline (the quote-in-interpolation bug read
    # VoiceViews.swift as one literal from line 546 to 643, then fell back in step), and a reload-less handler after
    # all of them is still found
    literals: list[str] = []
    _swift_code_only(_swift_source(), literals)
    assert [s[:80] for s in literals if "\n" in s and not s.lstrip("#").startswith('"""')] == []
    assert len(_terminate_handlers_without_reload(_swift_source() + "\n" + head + "}")) == 1


def test_dash_snapshot_contract_shape(tmp_path, monkeypatch):
    """dash.snapshot() always returns the required top-level keys consumed by dashboard.html."""
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(json.dumps({"ts": 1700000000, "rows": []}))
    monkeypatch.setattr(dash.greenlight, "orca", lambda *a, **kw: {"worktrees": [], "terminals": [], "repos": []})
    snap = dash.snapshot()
    assert isinstance(snap, dict)
    for required in ("ts", "pucks"):
        assert required in snap, f"dash.snapshot() missing required key {required!r}"
    assert isinstance(snap["pucks"], list)


def test_diag_summary_contract_shape(tmp_path, monkeypatch):
    """diag.summary() returns stable structured keys with zero leaked free-text."""
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(diag, "_leak", False)
    s = diag.summary(diag.since("24h"))
    for key in ("version", "env", "config", "events", "spans", "attention"):
        assert key in s, f"diag.summary() missing key {key!r}"
    # Verify JSON round-trip succeeds cleanly
    encoded = json.dumps(s)
    assert json.loads(encoded)["version"] == s["version"]


def test_model_selector_swift_contracts():
    """Reusable ModelSelector avoids SwiftUI macros, uses valid DS icons, and powers all 6 Settings model pickers."""
    import icons

    selector_src = _read("app/Sources/ModelSelector.swift")
    views_src = "\n".join(
        _read(f"app/Sources/{name}")
        for name in ("SettingsMacPanes.swift", "SettingsHostPanes.swift", "SettingsView.swift", "Views.swift")
    )
    catalog_src = _read("app/Sources/ModelCatalog.swift")
    harnesses_gen_swift = _read("app/Sources/HarnessesGen.swift")

    # Command Line Tools swiftc has no SwiftUI macro plugin: @State and @Observable are disallowed
    assert "@State " not in selector_src and "@Observable" not in selector_src
    picker_src = _read("app/Sources/ModelPicker.swift")
    assert "@State " not in picker_src and "@Observable" not in picker_src
    assert "delegate.openModelPicker(request)" in selector_src  # the row's button opens the picker's window
    # All 6 Settings model selectors use the shared component (Chat model, Naming model, Workspace pages, Next-step suggestions,
    # Full send model, and each prompt button's own agent in Repositories › Prompts)
    selector_calls = re.findall(r"ModelSelector\([^)]*title:\s*\"([^\"]+)\"", views_src)
    assert selector_calls == ["Chat model", "Naming model", "Workspace pages", "Next-step suggestions", "Full send model", "\\(kindName) model"], selector_calls
    fallback_calls = re.findall(r"ModelSelector\([^)]*fallbacks:\s*\$c\.(\w+)", views_src)
    assert fallback_calls == ["modelFallbacks", "termNameFallbacks", "designFallbacks", "nextFallbacks"], fallback_calls
    # Every icon returned by ModelManufacturer.icon, modelIcon(for:harness:), and harnessIcon exists in brand/icons
    available_icons, errs = icons.load(ROOT)
    assert errs == []
    m_mfg = re.search(r"enum ModelManufacturer.*?^\}", catalog_src, re.S | re.M)
    m_ico = re.search(r"func modelIcon\(.*?^\}", catalog_src, re.S | re.M)
    m_har = re.search(r"static let marks: \[String: String\] = \[(.*?)\]", harnesses_gen_swift, re.S)
    assert m_mfg and m_ico and m_har
    referenced = set(re.findall(r'return\s+"([a-z0-9-]+)"', m_mfg.group(0) + "\n" + m_ico.group(0)))
    referenced.update(re.findall(r':\s*"([a-z0-9-]+)"', m_har.group(1)))
    assert referenced and referenced <= set(available_icons), f"unknown icons: {referenced - set(available_icons)}"


def test_approval_ttl_parity_between_chat_py_and_core_swift():
    import chat
    from chat_core import approvals

    approvals_src = _read("scripts/chat_core/approvals.py")
    core_src = _read("app/Sources/Core.swift")
    m_py = re.search(r"^APPROVAL_TTL\s*=\s*(\d+)", approvals_src, re.M)
    m_sw = re.search(r"static let approvalTTL:\s*TimeInterval\s*=\s*(\d+)", core_src)
    assert m_py and m_sw
    assert int(m_py.group(1)) == int(m_sw.group(1))
    assert chat.APPROVAL_TTL == approvals.APPROVAL_TTL == int(m_sw.group(1))


def test_wk_navigation_delegate_did_fail_signature():
    bridge = _read("app/Sources/DashboardBridge.swift")
    assert re.search(r"func webView\([^)]*,\s*didFail\s+[^:]+:\s*WKNavigation!,\s*withError", bridge)


def test_session_id_and_resume_contracts_across_python_swift_and_js():
    import harness

    iv_swift = _read("app/Sources/InputValidation.swift")
    sessions_js = _read("app/web/shared/sessions.js")
    harnesses_gen_js = _read("app/web/shared/harnesses_gen.js")
    dash_html = _read("app/dashboard.html")
    term_html = _read("app/terminal.html")

    assert harness.SESSION_ID_RE.pattern == r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}"
    assert "/^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$/" in sessions_js
    assert "/^mc-[\\w-]{1,64}$/" in sessions_js
    assert r"\Amc-[\w-]{1,64}\z" in iv_swift
    assert "// web:sessions:start" in dash_html and "// web:sessions:end" in dash_html
    assert "// web:sessions:start" in term_html and "// web:sessions:end" in term_html
    assert '<script id="harnesses-gen">' in dash_html and '<script id="harnesses-gen">' in term_html
    assert "HARNESS_RESUME_ID" in sessions_js
    for h_name in harness.H:
        assert f"{h_name}:" in harnesses_gen_js, f"missing HARNESS_RESUME_ID entry for harness {h_name}"


def test_thinking_visual_parity_between_swift_and_stage_html():
    canvas_swift = _read("app/Sources/ChatCanvas.swift")
    stage_html = _read("app/stage.html")

    m_enum = re.search(r"enum ThinkingVisual: String, CaseIterable \{\s*case\s+([^\n]+)", canvas_swift)
    assert m_enum
    swift_cases = [c.strip() for c in m_enum.group(1).split(",")]
    assert len(swift_cases) >= 5

    m_ret = re.search(r"return\s*\{([^}]+)\};", stage_html[stage_html.index("const VISUALS ="):])
    assert m_ret
    js_keys = [k.strip().split(":")[0].strip() for k in m_ret.group(1).split(",") if k.strip()]
    assert swift_cases == js_keys


def test_osc_resume_allowlist_and_regex_parity():
    import osc

    term_html = _read("app/terminal.html")
    assert osc.RESUME_ID_RE.pattern == r"^[A-Za-z0-9_.:-]{1,128}$"
    assert osc.SAFE_VIM_SESSION_RE.pattern == r"^/[\w./@+-]{1,400}\.vim$"
    assert "const RESUME_ID_RE = /^[A-Za-z0-9_.:-]{1,128}$/" in term_html
    assert r"SAFE_VIM_RE = /^\/[\w./@+-]{1,400}\.vim$/" in term_html
    assert "7577" in term_html


def test_shared_web_blocks_and_gl_layering_invariants():
    import web_build

    assert web_build.check(ROOT) == []
    assert check_safety.check_gl_layering(ROOT) == []
    assert check_safety.check_swift_eval_js(ROOT) == []
    assert check_safety.check_stage_web_isolated(ROOT) == []


def test_eval_js_check_looks_past_a_commented_out_call(tmp_path):
    src = tmp_path / "app/Sources/Probe.swift"
    src.parent.mkdir(parents=True)
    src.write_text('// web.evaluateJavaScript("old(\\(name))")\nweb.evaluateJavaScript("go(\\(name))")\n')
    assert check_safety.check_swift_eval_js(tmp_path) == [
        "app/Sources/Probe.swift:2: raw interpolation in evaluateJavaScript (use callJS/callJSRawJSON)"]


def test_swift_raw_strings_end_at_their_own_quote():
    nested = r'"\(#"x"y)"#)"'  # a raw string inside an interpolation, holding a quote and a paren
    backslash = r'#"a\"#'  # a raw string's backslash doesn't escape its closing quote
    for literal in (nested, backslash):
        assert check_safety._skip_swift_string(literal + ' + "tail"', 0) == len(literal), literal


def test_ws_state_activity_cap_used_consistently():
    import ws_state

    assert isinstance(ws_state.CAPS.get("activity"), int) and ws_state.CAPS["activity"] >= 40
    assert ws_state.CAPS["activity"] >= 500
    dash_src = _read("scripts/dash_rpc/snapshot.py") + _read("scripts/dash_rpc/admin.py")
    assert 'ws_state.CAPS["activity"]' in dash_src
    html = _read("app/dashboard.html")
    m = re.search(r"const FS_KEPT\s*=\s*(\d+);", html)
    assert m and int(m.group(1)) == ws_state.CAPS["activity"], f"FS_KEPT drifted from ws_state.CAPS['activity']: {m and m.group(1)}"


# Every place that lists *all* harnesses, so adding one to harness.H fails here with each site it still misses
# (the harness skill, .claude/skills/harness/SKILL.md, walks through them). Lists that hold a subset by design
# (bughunt's review-safe set, session_reaper.TRANSCRIPTS, llmInvocation's three, ...) are not here.
_HARNESS_LIST_SITES = [  # (file, regex whose group 1 holds the list, names it may leave out)
    ("scripts/harness.py", r"TEXT_CONTROLS: [^=]+ = \{(.*?)\n\}", ()),  # argv's toolless permissions
    ("scripts/dash_rpc/turn.py", r"agent_label = \{(.*?)\}", ()),
    ("scripts/ade_basement.py", r"osc_app in \((.*?)\)", ()),
    ("scripts/harness.py", r"_MODEL_HARNESSES = \((.*?)\n\)", ()),  # models(): every installed harness
    ("scripts/chat.py", r'"Agents:.*?\((.*?)\) each run', ()),
    ("scripts/auto.py", r"--provider ([\w|]+)", ()),
    ("SKILL.md", r"--provider ([\w|]+)", ()),
    ("scripts/uitest.py", r"stub_harnesses = .*? in \((.*?)\)\}", ()),
    ("scripts/uitest.py", r"for name in \((.*?)\):\n\s+p = bindir / name", ("claude", "codex")),  # those two have their own stubs
    ("app/Sources/App.swift", r'd\["harness"\] as\? String, \[(.*?)\]\.contains', ()),
    ("app/Sources/HarnessesGen.swift", r"static let bundledModels: \[\(String, String\)\] = \[(.*?)\n    \]", ()),  # each harness's "default" entry
    ("app/Sources/HarnessesGen.swift", r"static let knownHarnesses: Set<String> = \[(.*?)\]", ()),
    ("app/Sources/HarnessesGen.swift", r"static let fallbackOrder: \[String\] = \[(.*?)\]", ()),
    ("app/Sources/HarnessesGen.swift", r"static func displayName\((.*?)\n    \}", ()),
    ("app/dashboard.html", r"const HARNESS = \{(.*?)\};", ()),
    ("app/terminal.html", r"const KNOWN_AGENTS = new Set\(\[(.*?)\]\)", ()),
    ("app/terminal.html", r"const agentLabel = a => \(\{(.*?)\}\[", ()),
    ("app/terminal.html", r"const RESUME_ALLOW = new Set\(\[(.*?)\]\)", ()),
]


def _listed_harnesses(body, names):
    """Names in a captured list, excluding comments that cannot add an entry."""
    uncommented = re.sub(r"(?m)#.*$|//.*$", "", body)
    return {h for h in names if re.search(rf"(?<![\w-]){re.escape(h)}(?![\w-])", uncommented, re.I)}


def test_harness_list_ignores_comments():
    source = _read("scripts/harness.py")
    m = re.search(_HARNESS_LIST_SITES[0][1], source, re.S)
    assert m
    without_key = re.sub(r'^\s*"gemini": .*?,$', "", m.group(1), flags=re.M)
    assert without_key != m.group(1)
    assert "gemini" not in _listed_harnesses(without_key, {"gemini"})


def test_every_harness_list_names_every_harness():
    import ade_basement
    import ade_common
    import external
    import greenlight
    import harness
    import harness_limits
    import last_agent
    import orchestrate
    import osc
    import usage

    names = set(harness.H)
    missing = []
    for label, have in [("harness.CONTINUE", harness.CONTINUE), ("harness_limits.KNOWN_HARNESSES", harness_limits.KNOWN_HARNESSES),
                        ("last_agent.HARNESSES", last_agent.HARNESSES), ("last_agent.CMDS", last_agent.CMDS),
                        ("orchestrate.AGENT_TOKENS", orchestrate.AGENT_TOKENS), ("greenlight._KNOWN_AGENTS", greenlight._KNOWN_AGENTS),
                        ("external.AGENTS", external.AGENTS), ("osc.RESUME_ALLOWLIST", osc.RESUME_ALLOWLIST),
                        ("diag._AGENT_CLIS", diag._AGENT_CLIS), ("usage.NAMES", usage.NAMES), ("usage.SOURCES", usage.SOURCES)]:
        missing += [f"{label}: {h}" for h in sorted(names - set(have))]
    assert set(harness.LOGIN_CHECKED) == set(diag._LOGIN), (harness.LOGIN_CHECKED, diag._LOGIN)
    missing += [f"ade_basement.agent_type: {h}" for h in sorted(names) if ade_basement.agent_type("", h) != h]
    for label, rx in [("harness_limits.AUTH_ERR_RE", harness_limits.AUTH_ERR_RE), ("ade_common.DEAD_RE", ade_common.DEAD_RE)]:
        missing += [f"{label} (`Run {h} login`): {h}" for h in sorted(names) if not rx.search(f"Run `{h} login`")]
    for rel, pattern, skip in _HARNESS_LIST_SITES:
        m = re.search(pattern, _read(rel), re.S | re.M)
        assert m, f"{rel}: anchor {pattern!r} no longer matches; point _HARNESS_LIST_SITES at the list's new spot"
        missing += [f"{rel} /{pattern}/: {h}" for h in sorted(names - set(skip) - _listed_harnesses(m.group(1), names))]
    assert not missing, "harness lists missing a harness:\n  " + "\n  ".join(missing)


def test_harness_checklist_trigger() -> None:
    import bughunt_quality

    # Each path alone must survive bughunt's cap (first 15 entries, 320 chars each).
    skill = ".claude/skills/harness/SKILL.md"
    for path in (
        "app/Sources/ModelCatalog.swift", "scripts/harness.py", "scripts/usage.py",
        "contracts/harnesses.json", "scripts/contracts.py", "scripts/web_build.py",
        "scripts/harness_models.py", "scripts/harnesses/__init__.py", "scripts/harnesses/claude.py",
    ):
        hits = bughunt_quality._match_lifecycle_checklist(ROOT, {path})
        assert any(skill in hit for hit in hits), (path, hits)
    assert all(skill not in hit for hit in bughunt_quality._match_lifecycle_checklist(ROOT, {"scripts/away.py"}))


def _keychain_accounts(src: str) -> tuple[set[str], set[str]]:
    """Return (asked, read) Keychain account literals from askKey("<acct>", ...) and keychain("<acct>") calls."""
    literals: list[str] = []
    code = _swift_code_only(src, literals)
    it = iter(range(len(literals)))
    indexed = re.sub(r'""', lambda _: f'"<{next(it)}>"', code)

    def _literal_account(idx_str: str) -> str | None:
        m = re.fullmatch(r'"([^"\\\n]+)"', literals[int(idx_str)])
        return m.group(1) if m else None

    asked = {a for i in re.findall(r'\baskKey\(\s*"<(\d+)>"', indexed) if (a := _literal_account(i))}
    read = {a for i in re.findall(r'\bkeychain\(\s*"<(\d+)>"\s*\)', indexed) if (a := _literal_account(i))}
    return asked, read


def test_settings_keychain_accounts_have_readers():
    """Every Settings Keychain prompt writes an account that the app actually reads (#208: no orphaned Anthropic key)."""
    src = _swift_source()
    asked, read = _keychain_accounts(src)
    assert {"openai", "gemini", "elevenlabs"} <= asked
    assert "anthropic" not in asked
    assert asked - read == set()
    # Probe appended after all real Swift sources, preceded by nested interpolation/comment/hash delimiters
    # and raw/multiline strings mentioning keychain("Orphan.Key"), to prove the lexer stays in step and ignores
    # non-code strings, comments, and write-only keychain calls across arbitrary account names.
    tricky = (
        'let s = #"a \\#("b /* } #") c"#\n'
        'let raw = #"keychain("Orphan.Key") askKey("Spoof", "S", "t")"#\n'
        'let multi = """\nkeychain("Orphan.Key")\n"""\n'
    )
    probe = (
        tricky
        + '/* nested /* comment */ keychain("Orphan.Key") */\n'
        + '// keychain("Orphan.Key")\n'
        + 'actions.askKey("Orphan.Key", "Orphan", "test")\n'
        + '_ = keychain("Orphan.Key", set: "x")\n'
    )
    p_asked, p_read = _keychain_accounts(src + "\n" + probe)
    assert p_asked - p_read == {"Orphan.Key"}
    assert "Spoof" not in p_asked
    p2_asked, p2_read = _keychain_accounts(src + "\n" + probe + '_ = keychain("Orphan.Key")\n')
    assert p2_asked - p2_read == set()


def test_every_script_starts_with_pythonsafepath():
    """PYTHONSAFEPATH=1 in a shell profile leaves a script's own folder off sys.path: each one adds it before its first import from there."""
    probe = ("import runpy, sys\n"
             "for f in sys.argv[1:]:\n"
             "    path, mods = list(sys.path), set(sys.modules)\n"
             "    try: runpy.run_path(f, run_name='probe')\n"
             "    except ModuleNotFoundError as e: print(f, e)\n"
             "    sys.path[:] = path\n"
             "    for m in set(sys.modules) - mods:\n"
             "        if (getattr(sys.modules[m], '__file__', '') or '').startswith(sys.argv[1].rpartition('/')[0]): del sys.modules[m]\n")
    scripts = [str(p) for p in sorted((ROOT / "scripts").glob("*.py")) if "__main__" in p.read_text()]
    p = subprocess.run([sys.executable, "-c", probe, *scripts], capture_output=True, text=True, env=os.environ | {"PYTHONSAFEPATH": "1"}, timeout=120)
    assert len(scripts) > 50 and (p.returncode, p.stdout) == (0, ""), p.stdout + p.stderr[-1500:]


def test_the_apps_button_note_is_the_one_python_looks_for():
    """decisions.button_prompt keeps a dashboard button's prompt from answering a question: it must know the app's own words."""
    import decisions
    note = re.search(r'^let buttonNote = "(.*)\\n"$', _read("app/Sources/StageProtocol.swift"), re.M)
    assert note
    assert decisions.button_prompt(note[1] + "\nWhy is lamp stuck?") and decisions.reply_of(note[1] + "\nWhy?") == "Why?"


def test_secondary_host_metrics_thresholds_match_python():
    """SecondaryHostMetrics.Thresholds in Swift must stay in sync with scripts/host_metrics.py DEFAULT_THRESHOLDS."""
    import host_metrics
    swift_src = _read("app/Sources/SecondaryHostMetrics.swift")
    m = re.search(r"\bstruct\s+Thresholds\b[^{]*\{(.*?)\}", swift_src, re.S)
    assert m, "Could not find SecondaryHostMetrics.Thresholds"
    swift_vals = {
        re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower(): float(val)
        for name, val in re.findall(r"\b(?:let|var)\s+(\w+)\s*:\s*Double\s*=\s*([0-9.]+)", m.group(1))
    }
    assert swift_vals == host_metrics.DEFAULT_THRESHOLDS, (
        f"Swift SecondaryHostMetrics.Thresholds drifted from host_metrics.DEFAULT_THRESHOLDS: "
        f"{swift_vals} != {host_metrics.DEFAULT_THRESHOLDS}"
    )
