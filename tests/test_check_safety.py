"""Unit tests for Greenlight's quality guardrails: check_safety.py, check_diff_quality.py, run_py_tests.py, and agent_hook.py."""
import io
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import agent_hook
import check_diff_quality
import check_safety
import run_py_tests


def make_clean_repo(tmp: Path):
    (tmp / "app" / "Sources").mkdir(parents=True)
    (tmp / "scripts").mkdir(parents=True)
    (tmp / "tests").mkdir(parents=True)
    (tmp / "app" / "Sources" / "Config.swift").write_text('let ud: UserDefaults = UserDefaults.standard\n')
    (tmp / "app" / "Sources" / "App.swift").write_text(
        'web.callJS("mc.openPage", [name])\n'
        'ud.set(true, forKey: "flag")\n'
    )
    (tmp / "app" / "Sources" / "VoiceEngine.swift").write_text(
        'lazy var stageWeb: WKWebView = {\n    let v = WKWebView()\n    return v\n}()\n'
    )
    (tmp / "scripts" / "ok.py").write_text('import subprocess\nsubprocess.run(["ls"])\n')
    for page in ("dashboard.html", "terminal.html", "stage.html"):
        (tmp / "app" / page).write_text(
            '<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'self\'">'
            '<script>const ok = 1 + 2;</script>\n'
        )
    (tmp / "tests" / "test_ok.cjs").write_text("const x = 42;\n")


def init_git(repo: Path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.invalid"], check=True)


# 1. Clean synthetic repo passes every check_safety guardrail
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    make_clean_repo(root)
    assert check_safety.run_all(root) == [], check_safety.run_all(root)

    # 2. Catches single-line, multi-line, inner-paren, leading-paren, triple-quoted, unquoted, and raw-string interpolation in evaluateJavaScript
    (root / "app" / "Sources" / "App.swift").write_text(
        'web.evaluateJavaScript("mc.open(\\"\\(name)\\")")\n'
        'web.evaluateJavaScript(\n    "term.go(\'\\(x)\')"\n)\n'
        'web.evaluateJavaScript("foo(1); bar(\'\\(u)\')")\n'
        'web.evaluateJavaScript("""\n  mc.open("\\(u)")\n""")\n'
        'cb() { web.evaluateJavaScript(\n    "mc.open(\'\\(u)\')"\n) }\n'
        'web.evaluateJavaScript("mc.mode(\\(x))")\n'
        'web.evaluateJavaScript(#"f(\\#(x))"#)\n'
        'web.evaluateJavaScript(#"a") + \\#(x)"#)\n'
    )
    eval_errs = check_safety.check_swift_eval_js(root)
    assert len(eval_errs) == 8, eval_errs
    # Also catches raw non-interpolated concatenation, variable arguments, and multi-statement JS while allowing safe zero-arg calls
    (root / "app" / "Sources" / "App.swift").write_text(
        'web.evaluateJavaScript("mc.open(\\"\\(name)\\")") // safety-ok\n'
        'web.evaluateJavaScript("term.focus()")\n'
        'web.evaluateJavaScript("mc.run(" + untrusted + ")")\n'
        'web.evaluateJavaScript(expr)\n'
        'web.evaluateJavaScript("alert(1); term.focus()")\n'
    )
    raw_errs = check_safety.check_swift_eval_js(root)
    assert [e.split(":")[1] for e in raw_errs] == ["3", "4", "5"], raw_errs
    (root / "app" / "Sources" / "App.swift").write_text(
        'web.evaluateJavaScript("mc.open(\\"\\(name)\\")") // safety-ok\n'
        'web.evaluateJavaScript("term.focus()")\n'
    )
    assert check_safety.check_swift_eval_js(root) == []

    # 2b. The Swift string lexer steps over interpolations whole: a quote, paren or `#"` inside `\(...)` belongs to
    # the code there, not to the outer string, so the literal ends at its own closing quote (and an escaped backslash
    # before `(`, as in the last case, starts no interpolation)
    for lit in ('"[\\(String(repeating: "#", count: f))]"', '"\\(a ?? "/*")"', '"\\(f(")"))"', '#"x \\#(g("\\"#")) y"#',
                '"""\n\\(x ? "\\"\\"\\"" : "")\n"""', '"a\\\\(b"'):
        assert check_safety._skip_swift_string(lit + " rest", 0) == len(lit), lit
    # an unterminated interpolation runs to the end of the text, never past it
    assert check_safety._skip_swift_string('"\\(f(', 0) == 5
    assert check_safety._extract_brace_block('{ s = "\\(x ? "}" : "")"; reload() } tail', 0).endswith("reload() }")

    # 3. Catches stray UserDefaults.standard outside Config.swift / App.swift cleanup
    (root / "app" / "Sources" / "Views.swift").write_text('let x = UserDefaults.standard.bool(forKey: "a")\n')
    ud_errs = check_safety.check_swift_user_defaults(root)
    assert len(ud_errs) == 1 and "Views.swift:1" in ud_errs[0], ud_errs
    (root / "app" / "Sources" / "Views.swift").unlink()

    # 3b. Catches SwiftUI macros the CLT swiftc can't expand; @StateObject, @FocusState and comments pass
    (root / "app" / "Sources" / "Views.swift").write_text(
        '@State private var a = false\n@Observable final class M {}\n'
        '@StateObject private var b = Flag()  // not @State\n@FocusState private var f: Bool\n// @State is a macro\n'
    )
    macro_errs = check_safety.check_swift_macros(root)
    assert [e.split(":")[1] for e in macro_errs] == ["1", "2"], macro_errs
    # the iPhone app always builds with Xcode, so its macros pass, but every other Swift check covers it
    phone = root / "ios" / "Greenlight" / "App.swift"
    phone.parent.mkdir(parents=True)
    phone.write_text("@State private var a = false\n")
    assert phone in check_safety.swift_files(root)
    assert check_safety.check_swift_macros(root) == macro_errs
    phone.unlink()
    (root / "app" / "Sources" / "Views.swift").unlink()

    # 4. Catches WKScriptMessageHandler attached to stageWeb or StageWebViewFactory (allowing addUserScript)
    (root / "app" / "Sources" / "VoiceEngine.swift").write_text(
        'lazy var stageWeb: WKWebView = {\n    c.userContentController.add(self, name: "x")\n}()\n'
    )
    assert len(check_safety.check_stage_web_isolated(root)) == 1
    (root / "app" / "Sources" / "VoiceEngine.swift").write_text(
        'lazy var stageWeb: WKWebView = {\n    return StageWebViewFactory.make(url: nil, nav: n)\n}()\n'
    )
    (root / "app" / "Sources" / "ChatCanvas.swift").write_text(
        'enum StageWebViewFactory {\n    static func make() {\n        cfg.userContentController.addUserScript(s)\n    }\n}\n'
    )
    assert check_safety.check_stage_web_isolated(root) == []
    (root / "app" / "Sources" / "ChatCanvas.swift").write_text(
        'enum StageWebViewFactory {\n    static func make() {\n        cfg.userContentController.add(handler, name: "x")\n    }\n}\n'
    )
    stage_errs = check_safety.check_stage_web_isolated(root)
    assert len(stage_errs) == 1 and "StageWebViewFactory" in stage_errs[0], stage_errs
    # The reply-capable addScriptMessageHandler is a message handler too, in a block or on one stageWeb line
    (root / "app" / "Sources" / "ChatCanvas.swift").write_text(
        'enum StageWebViewFactory {\n    static func make() {\n'
        '        cfg.userContentController.addScriptMessageHandler(h, contentWorld: .page, name: "x")\n    }\n}\n'
    )
    stage_errs = check_safety.check_stage_web_isolated(root)
    assert len(stage_errs) == 1 and "StageWebViewFactory" in stage_errs[0], stage_errs
    (root / "app" / "Sources" / "ChatCanvas.swift").unlink()
    (root / "app" / "Sources" / "VoiceEngine.swift").write_text(
        'stageWeb.configuration.userContentController.addScriptMessageHandler(h, contentWorld: .page, name: "x")\n'
    )
    assert len(check_safety.check_stage_web_isolated(root)) == 1

    # 5. Catches unapproved shell=True in scripts/, scripts subpackages, AND app/kokoro.py
    (root / "scripts" / "bad.py").write_text('subprocess.run("ls", shell=True)\n')
    (root / "scripts" / "_gl").mkdir()
    (root / "scripts" / "_gl" / "bad_sub.py").write_text('os.system("ls")\n')
    (root / "app" / "kokoro.py").write_text('subprocess.run("echo", shell=True)\n')
    sh_errs = check_safety.check_python_shell_true(root)
    assert len(sh_errs) == 3, sh_errs
    (root / "scripts" / "bad.py").write_text('subprocess.run("ls", shell=True)  # noqa: S602\n')
    (root / "scripts" / "_gl" / "bad_sub.py").unlink()
    (root / "app" / "kokoro.py").unlink()
    assert check_safety.check_python_shell_true(root) == []

    # 5b. Pure-core modules can't reach an effect: directly, by alias, dynamically, through a sibling or a top-level script
    (root / "scripts" / "gl_core").mkdir(exist_ok=True)
    (root / "scripts" / "some_script.py").write_text("X = 1\n", encoding="utf-8")
    pure_target = root / "scripts" / "gl_core" / "brand_new.py"  # listed nowhere: pure by default
    for ok_src in (
        "import os\nimport re\nimport datetime\nfrom .lifecycle import x\nfrom . import report\nos.path.join('a', 'b')\nos.getenv('X')\n",
        "import importlib as _il\n_il.import_module('json')\n",
        "from concurrent.futures import ThreadPoolExecutor\n",
        "class Labels:\n    ProcessPoolExecutor = 'process'\nlabel = Labels.ProcessPoolExecutor\n",
    ):
        pure_target.write_text(ok_src, encoding="utf-8")
        assert check_safety.check_pure_core_effects(root) == [], ok_src
    for bad_src, named in (
        ("import subprocess\n", "`subprocess`"),
        ("def f():\n    import subprocess as sp\n", "`subprocess`"),
        ("import re, urllib.request\n", "`urllib`"),
        ("from http import client\n", "`http`"),
        ("from socket import create_connection\n", "`socket`"),
        ("import fcntl\n", "`fcntl`"),
        ("import os as _os\n_os.system('ls')\n", "`os.system`"),
        ("import os.path\nos.popen('ls')\n", "`os.popen`"),
        ("import os\nrun = os.execvp\n", "`os.execvp`"),
        ("import os\nos.posix_spawn('a', [], {})\n", "`os.posix_spawn`"),
        ("from os import kill as k\n", "`os.kill`"),
        ("__import__('ftplib')\n", "`ftplib`"),
        ("import importlib as _il\n_il.import_module('smtplib')\n", "`smtplib`"),
        ("from importlib import import_module as _im\n_im('xmlrpc.client')\n", "`xmlrpc`"),
        ("from . import lifecycle, forge\n", "`gl_core.forge`"),
        ("from .verify_store import f\n", "`gl_core.verify_store`"),
        ("from _gl import state_io\n", "`_gl.state_io`"),
        ("import _gl.proc\n", "`_gl.proc`"),
        ("import some_script\n", "`some_script`"),
        ("import imaplib\n", "`imaplib`"),
        ("import webbrowser\n", "`webbrowser`"),
        ("import os\nos.lockf(3, os.F_LOCK, 0)\n", "`os.lockf`"),
        ("from concurrent.futures import ProcessPoolExecutor\n", "`ProcessPoolExecutor`"),
        ("from concurrent import futures\nfutures.ProcessPoolExecutor()\n", "`ProcessPoolExecutor`"),
        ("import concurrent.futures\nconcurrent.futures.ProcessPoolExecutor()\n", "`ProcessPoolExecutor`"),
        ("import concurrent.futures as cf\ncf.ProcessPoolExecutor()\n", "`ProcessPoolExecutor`"),
        ("from concurrent.futures.process import ProcessPoolExecutor as Pool\n", "`ProcessPoolExecutor`"),
        ("import concurrent.futures.process as proc\n", "`ProcessPoolExecutor`"),
        ("import concurrent.futures.thread\nconcurrent.futures.ProcessPoolExecutor()\n", "`ProcessPoolExecutor`"),
        ("import importlib\nimportlib.import_module('concurrent.futures').ProcessPoolExecutor()\n", "`ProcessPoolExecutor`"),
        ("import scripts._gl.proc as proc\n", "`_gl.proc`"),
        ("from scripts import some_script\n", "`some_script`"),
    ):
        pure_target.write_text(bad_src, encoding="utf-8")
        pure_errs = check_safety.check_pure_core_effects(root)
        assert len(pure_errs) == 1 and named in pure_errs[0], (bad_src, pure_errs)
        assert pure_errs[0].startswith("scripts/gl_core/brand_new.py:"), pure_errs
        assert pure_errs[0] in check_safety.run_all(root)
    pure_target.write_text("def broken(:\n", encoding="utf-8")
    syn_errs = check_safety.check_pure_core_effects(root)
    assert len(syn_errs) == 1 and "syntax error" in syn_errs[0], syn_errs
    pure_target.unlink()
    nested = root / "scripts" / "gl_core" / "sub" / "deep.py"  # a subpackage is no way round it
    nested.parent.mkdir()
    for bad_src, named in (
        ("import subprocess\n", "`subprocess`"),
        ("from ..forge import x\n", "`gl_core.forge`"),
        ("from .. import forge\n", "`gl_core.forge`"),
        ("from ... import some_script\n", "`some_script`"),
    ):
        nested.write_text(bad_src, encoding="utf-8")
        nested_errs = check_safety.check_pure_core_effects(root)
        assert len(nested_errs) == 1 and named in nested_errs[0], (bad_src, nested_errs)
        assert nested_errs[0].startswith("scripts/gl_core/sub/deep.py:"), nested_errs
    nested.write_text("from . import forge\nfrom ..lifecycle import x\n", encoding="utf-8")  # sub's own forge, not gl_core's
    assert check_safety.check_pure_core_effects(root) == []
    effects = check_safety.EFFECT_MODULES
    check_safety.EFFECT_MODULES = effects | {"gl_core.sub.io"}  # an effect module may be nested too
    try:
        nested.write_text("import gl_core.sub.io.client\n", encoding="utf-8")
        assert [e.split(": ", 1)[1] for e in check_safety.check_pure_core_effects(root)] == [
            "pure-core module must not import effect module `gl_core.sub.io`"]
        nested.write_text("import gl_core.sub.iota\n", encoding="utf-8")
        assert check_safety.check_pure_core_effects(root) == []
    finally:
        check_safety.EFFECT_MODULES = effects
    nested.unlink()
    nested.parent.rmdir()
    effect_target = root / "scripts" / "gl_core" / "forge.py"
    effect_target.write_text("import subprocess\n", encoding="utf-8")
    assert check_safety.check_pure_core_effects(root) == []
    effect_target.unlink()
    (root / "scripts" / "some_script.py").unlink()

    # 6. Catches missing CSP and inline handlers (even on the same line as allowed avatar onerror)
    (root / "app" / "dashboard.html").write_text('<button onclick="evil()">x</button>\n')
    html_errs = check_safety.check_html_csp_and_handlers(root)
    assert len(html_errs) == 2, html_errs
    (root / "app" / "dashboard.html").write_text(
        '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">\n'
        '<img onerror="this.remove()" onclick="evil()">\n'
    )
    assert len(check_safety.check_html_csp_and_handlers(root)) == 1
    (root / "app" / "dashboard.html").write_text(
        '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">'
        '<img onerror="this.remove()">\n'
    )
    assert check_safety.check_html_csp_and_handlers(root) == []

    # 7. Catches broken JS syntax & unsafe dynamic JS/debugger in inline <script> and tests/*.cjs
    (root / "app" / "dashboard.html").write_text(
        '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">\n'
        '<script>\nconst x = eval("1+1");\ndebugger;\n</script>\n'
    )
    unsafe_js = check_safety.check_js_unsafe_patterns(root)
    assert len(unsafe_js) == 2, unsafe_js
    if shutil.which("node"):
        # Valid classic script, module script, .js, and shebang/top-level-return .cjs all pass in 1 node process
        (root / "app" / "dashboard.html").write_text(
            '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">\n'
            '<script>\nconst ok1 = 1;\n</script>\n'
            '<script type="module">\nexport const ok2 = 2;\n</script>\n'
        )
        (root / "tests" / "test_ok.cjs").write_text("#!/usr/bin/env node\nconst x = 42;\nreturn x;\n")
        (root / "tests" / "test_ok2.js").write_text("const y = 7;\n")
        (root / "scripts" / "tool.cjs").write_text("#!/usr/bin/env node\nconst z = 9;\n")
        node_calls = []
        orig_run = subprocess.run

        def _count_node(*args, **kwargs):
            cmd = args[0] if args else kwargs.get("args", [])
            if isinstance(cmd, list | tuple) and cmd and "node" in Path(str(cmd[0])).name:
                node_calls.append(cmd)
            return orig_run(*args, **kwargs)

        with mock.patch("subprocess.run", side_effect=_count_node):
            assert check_safety.check_js_syntax(root) == []
        assert len(node_calls) == 1, f"expected 1 batched node process, got {len(node_calls)}"

        # Broken classic <script>, <script type="module">, .cjs, and .js are all caught with accurate file/line
        (root / "app" / "stage.html").write_text(
            '<meta http-equiv="Content-Security-Policy" content="default-src \'self\'">\n'
            '<script>\nconst ok = 1;\nfunction broken( { return 1; }\n</script>\n'
            '<script type="module">\nexport const good = 1;\nconst bad = ;\n</script>\n'
        )
        (root / "tests" / "test_ok.cjs").write_text("const a = 1;\nconst = ;\n")
        (root / "tests" / "test_ok2.js").write_text("const b = 1;\nconst c = 2;\nconst = ;\n")
        js_errs = check_safety.check_js_syntax(root)
        assert len(js_errs) == 4, js_errs
        assert any("app/stage.html:4" in e for e in js_errs), js_errs
        assert any("app/stage.html:8" in e and "/private" not in e for e in js_errs), js_errs
        assert any("tests/test_ok.cjs:2" in e for e in js_errs), js_errs
        assert any("tests/test_ok2.js:3" in e for e in js_errs), js_errs

        # Real repo syntax check stays batched in a single node process
        node_calls.clear()
        with mock.patch("subprocess.run", side_effect=_count_node):
            assert check_safety.check_js_syntax(ROOT) == []
        assert len(node_calls) == 1, f"expected 1 batched node process on ROOT, got {len(node_calls)}"

# 8. run_py_tests classifies and executes script, pytest, hybrid ('both'), syntax-error, and empty suites + coverage
with tempfile.TemporaryDirectory() as td:
    d = Path(td)
    f_pytest = d / "test_a.py"
    f_pytest.write_text("def test_one():\n    assert 1 == 1\n")
    f_script = d / "test_b.py"
    f_script.write_text("assert 2 + 2 == 4\n")
    f_both = d / "test_both.py"
    f_both.write_text('def test_ok():\n    assert True\nif __name__ == "__main__":\n    assert False\n')
    assert run_py_tests.classify_test_file(f_pytest) == "pytest"
    assert run_py_tests.classify_test_file(f_script) == "script"
    assert run_py_tests.classify_test_file(f_both) == "both"
    # Hybrid file fails because its __main__ block asserts False (not silently skipped by pytest)
    assert run_py_tests.main(["--tests-dir", str(d)]) == 1
    f_both.unlink()
    assert run_py_tests.main(["--tests-dir", str(d)]) == 0

    # UI suite prefix matching excludes test_uitest_relaunch.py but keeps test_uitest_unit.py
    assert run_py_tests.is_ui_suite("test_uitest.py")
    assert run_py_tests.is_ui_suite("test_uitest_l1.py")
    assert run_py_tests.is_ui_suite("test_uitest_palette.py")
    assert run_py_tests.is_ui_suite("test_uitest_relaunch.py")
    assert not run_py_tests.is_ui_suite("test_uitest_unit.py")
    assert not run_py_tests.is_ui_suite("test_other.py")

    # Empty and SyntaxError test files fail cleanly without crashing collection
    (d / "test_empty.py").write_text('"""doc only"""\ndef helper():\n    return 1\n')
    assert run_py_tests.classify_test_file(d / "test_empty.py") == "empty"
    (d / "test_syntax.py").write_text("def broken(:\n")
    assert run_py_tests.main(["--tests-dir", str(d)]) == 1

# 9. check_diff_quality: hunk-safe parsing, staged blobs, base-ref fail-closed, legacy sigs
sample_diff = """diff --git a/app/Sources/App.swift b/app/Sources/App.swift
--- a/app/Sources/App.swift
+++ b/app/Sources/App.swift
@@ -10,0 +11,5 @@
+web.evaluateJavaScript("mc.run(\\(x))")
+web.evaluateJavaScript("term.focus()")
+web.evaluateJavaScript("mc.ok(\\(y))") // safety-ok
+web.evaluateJavaScript("alert(1); term.focus()")
+web.evaluateJavaScript("ok()"); web.evaluateJavaScript("evil(\\(x))")
"""
added = check_diff_quality.parse_added_lines(sample_diff)
assert list(added["app/Sources/App.swift"]) == [11, 12, 13, 14, 15], added

# Adding literal `++ /dev/null` inside a hunk must not corrupt parse_added_lines
tricky_diff = """diff --git a/scripts/m.py b/scripts/m.py
--- a/scripts/m.py
+++ b/scripts/m.py
@@ -1,0 +2,2 @@
+++ /dev/null
+breakpoint()
"""
parsed_tricky = check_diff_quality.parse_added_lines(tricky_diff)
assert parsed_tricky == {"scripts/m.py": {2: "++ /dev/null", 3: "breakpoint()"}}, parsed_tricky

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    (root / "scripts").mkdir()
    big_fn = "def huge(a=1):\n" + "".join(f"    x{i} = {i}\n" for i in range(105)) + "    return x0\n"
    (root / "scripts" / "big.py").write_text(big_fn)
    assert len(check_diff_quality.check_new_func_lengths(root, {"scripts/big.py": {1: "def huge(a=1):"}}, max_lines=100)) == 1
    assert check_diff_quality.check_new_func_lengths(root, {"scripts/big.py": {50: "    x49 = 49"}}, max_lines=100) == []

    # 10. Ruff, mypy, shellcheck, diff.noprefix=true, missing --base, --staged blob check, legacy sig edit
    (root / "scripts" / "typed.py").write_text(
        "def old_fn(x: int) -> int:\n    return 'bad-legacy'\ndef new_fn(y: int) -> int:\n    return 'bad-new'\n"
    )
    if shutil.which("uv") or shutil.which("mypy"):
        mypy_errs = check_diff_quality.check_mypy_on_added(root, {"scripts/typed.py": {4: "    return 'bad-new'"}})
        assert len(mypy_errs) == 1 and ":4:" in mypy_errs[0], mypy_errs
        assert check_diff_quality.check_mypy_on_added(root, {"scripts/typed.py": {3: "def new_fn(y: int) -> int:"}}) == []

    if shutil.which("ruff"):
        (root / "scripts" / "linted.py").write_text("breakpoint()\nx = 1\n")
        assert any("T100" in e for e in check_diff_quality.check_ruff_on_added(root, {"scripts/linted.py": {1: "breakpoint()"}}))
        assert check_diff_quality.check_ruff_on_added(root, {"scripts/linted.py": {2: "x = 1"}}) == []

    if shutil.which("shellcheck"):
        (root / "scripts" / "bad.sh").write_text('#!/usr/bin/env bash\necho "$unassigned_var"\n')
        assert any("SC2154" in e for e in check_diff_quality.check_changed_shell(root, {"scripts/bad.sh": {2: 'echo "$unassigned_var"'}}))
        (root / "scripts" / "good.sh").write_text('#!/usr/bin/env bash\nset -euo pipefail\necho "$1"\n')
        assert check_diff_quality.check_changed_shell(root, {"scripts/good.sh": {3: 'echo "$1"'}}) == []

    git_repo = root / "repo"
    git_repo.mkdir()
    init_git(git_repo)
    subprocess.run(["git", "-C", str(git_repo), "config", "diff.noprefix", "true"], check=True)
    (git_repo / "scripts").mkdir()
    (git_repo / "scripts" / "mod.py").write_text(big_fn)
    subprocess.run(["git", "-C", str(git_repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(git_repo), "commit", "-qm", "init"], check=True)
    # Missing explicit --base must fail closed (exit 1), never silently exit 0
    assert check_diff_quality.main(["--path", str(git_repo), "--base", "origin/does-not-exist", "--skip-mypy"]) == 1
    assert check_diff_quality.main(["--path", str(git_repo), "--base", "main", "--skip-mypy"]) == 0
    # Editing signature of a pre-existing >100-line function must NOT trigger the new-function length cap
    (git_repo / "scripts" / "mod.py").write_text(big_fn.replace("def huge(a=1):", "def huge(a=2):"))
    assert check_diff_quality.main(["--path", str(git_repo), "--base", "main", "--skip-mypy"]) == 0
    # --staged checks the staged blob even if working tree was reverted AND works with diff.noprefix=true
    (git_repo / "scripts" / "mod.py").write_text("x = 1\nbreakpoint()\n")
    subprocess.run(["git", "-C", str(git_repo), "add", "scripts/mod.py"], check=True)
    (git_repo / "scripts" / "mod.py").write_text("x = 1\n")  # revert working tree without re-staging
    if shutil.which("ruff"):
        assert check_diff_quality.main(["--path", str(git_repo), "--staged", "--skip-mypy"]) == 1
    # --staged brings a staged module's package __init__.py along: a package module plus a staged importer of it
    # must not make mypy see the module twice (scripts/_gl/x.py as `x` and as `_gl.x`)
    subprocess.run(["git", "-C", str(git_repo), "reset", "-q"], check=True)
    (git_repo / "scripts" / "pkg").mkdir()
    (git_repo / "scripts" / "pkg" / "__init__.py").write_text("")
    (git_repo / "scripts" / "pkg" / "leaf.py").write_text("def f() -> int:\n    return 1\n")
    (git_repo / "scripts" / "user.py").write_text("from pkg import leaf\n\nN: int = leaf.f()\n")
    subprocess.run(["git", "-C", str(git_repo), "add", "scripts/pkg", "scripts/user.py"], check=True)
    subprocess.run(["git", "-C", str(git_repo), "commit", "-qm", "pkg"], check=True)
    (git_repo / "scripts" / "pkg" / "leaf.py").write_text("def f() -> int:\n    return 2\n")
    (git_repo / "scripts" / "user.py").write_text("from pkg import leaf\n\nN: int = leaf.f() + 1\n")
    subprocess.run(["git", "-C", str(git_repo), "add", "scripts/pkg/leaf.py", "scripts/user.py"], check=True)
    staged_added = {"scripts/pkg/leaf.py": {2: "    return 2"}, "scripts/user.py": {3: "N: int = leaf.f() + 1"}}
    stage_tmp, stage_root = check_diff_quality._materialize_staged(git_repo, staged_added)
    with stage_tmp:
        assert (stage_root / "scripts" / "pkg" / "__init__.py").is_file()
        if shutil.which("uv") or shutil.which("mypy"):
            assert check_diff_quality.check_mypy_on_added(stage_root, staged_added) == []

    # A merge being committed is measured against the target coming in: its own long function isn't the branch's, but one
    # the resolution adds is
    merge_repo = root / "merge-repo"
    (merge_repo / "scripts").mkdir(parents=True)
    init_git(merge_repo)
    def git_merge(*args):
        subprocess.run(["git", "-C", str(merge_repo), *args], check=True, capture_output=True)
    long_fn = "def {}():\n" + "    x = 1\n" * 129
    (merge_repo / "scripts" / "mod.py").write_text("A = 0\n")
    git_merge("add", "-A")
    git_merge("commit", "-qm", "base")
    git_merge("checkout", "-qb", "feature")
    (merge_repo / "scripts" / "mod.py").write_text("A = 1\n")
    git_merge("commit", "-qam", "feature")
    git_merge("checkout", "-q", "main")
    (merge_repo / "scripts" / "mod.py").write_text("A = 2\n")
    (merge_repo / "scripts" / "target.py").write_text(long_fn.format("from_target"))
    git_merge("add", "-A")
    git_merge("commit", "-qm", "target")
    git_merge("checkout", "-q", "feature")
    assert subprocess.run(["git", "-C", str(merge_repo), "merge", "-q", "main"], capture_output=True).returncode == 1
    (merge_repo / "scripts" / "mod.py").write_text("A = 3\n")
    git_merge("add", "-A")
    assert check_diff_quality.main(["--path", str(merge_repo), "--staged", "--skip-mypy"]) == 0
    (merge_repo / "scripts" / "mod.py").write_text("A = 3\n" + long_fn.format("in_resolution"))
    git_merge("add", "-A")
    assert check_diff_quality.main(["--path", str(merge_repo), "--staged", "--skip-mypy"]) == 1
    git_merge("commit", "-qm", "merged")  # the merge is over: a later commit is measured against HEAD again
    (merge_repo / "scripts" / "later.py").write_text(long_fn.format("later"))
    git_merge("add", "-A")
    assert check_diff_quality.main(["--path", str(merge_repo), "--staged", "--skip-mypy"]) == 1

# 11. agent_hook: bypasses, zero auto-approve, zero false positives, relative paths, termination reasons, configs
_rm_root = agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": "rm -rf /"}}})
assert _rm_root["decision"] == "deny" and "Refusing recursive rm" in _rm_root["reason"]
assert agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": "ls -la"}}}) == {"decision": "ask"}
assert agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": "git commit -m 'fix: block --no-verify'"}}}) == {"decision": "ask"}
assert agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": 'echo "git commit --no-verify"'}}}) == {"decision": "ask"}
for bad_cmd in (
    "git commit --no-verify -m x",
    "git commit -n -m x",
    "git commit -anm x",
    "git -C /tmp/repo commit --no-verify -m x",
    "git -c core.hooksPath=/dev/null commit -m x",
    'git commit -m "a; b" --no-verify',
    "git commit \\\n  --no-verify -m x",
    "git push --no-verify origin feat",
):
    assert agent_hook.handle_agy_pre_tool({"toolCall": {"args": {"CommandLine": bad_cmd}}})["decision"] == "deny", bad_cmd
    assert agent_hook.handle_claude_pre_bash({"tool_input": {"command": bad_cmd}})[0] == 2, bad_cmd

assert agent_hook.handle_agy_stop({"continuationActive": True, "cwd": str(ROOT)}) == {}
assert agent_hook.handle_agy_stop({"terminationReason": "MAX_INVOCATIONS", "cwd": str(ROOT)}) == {}
assert agent_hook.handle_agy_stop({"terminationReason": "MAX_TOKEN_BUDGET_EXCEEDED", "cwd": str(ROOT)}) == {}
assert agent_hook.handle_claude_pre_bash({"tool_input": {"command": "git push origin feat"}})[0] == 0

with tempfile.TemporaryDirectory() as td:
    repo = Path(td) / "proj"
    outside = Path(td) / "outside.py"
    outside.write_text("x = undefined_var\n")
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "app").mkdir()
    (repo / "scripts" / "check_safety.py").write_text("import sys\n\nsys.exit(0)\n")
    bad_py = repo / "scripts" / "bad.py"
    bad_py.write_text("x = undefined_var\n")
    # Relative path resolved against cwd, and files outside cwd are ignored
    if shutil.which("ruff"):
        code, msg = agent_hook.handle_claude_post_edit({"tool_input": {"file_path": "scripts/bad.py"}, "cwd": str(repo)}, root=repo)
        assert code == 2 and "F821" in msg, (code, msg)
    assert agent_hook.handle_claude_post_edit({"tool_input": {"file_path": str(outside)}, "cwd": str(repo)}, root=repo) == (0, "")
    bad_py.write_text("x = 1\n")
    assert agent_hook.handle_claude_post_edit({"tool_input": {"file_path": "scripts/bad.py"}, "cwd": str(repo)}, root=repo) == (0, "")

    init_git(repo)
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
    assert agent_hook.handle_agy_stop({"continuationActive": False, "cwd": str(repo)}, root=repo) == {}
    if shutil.which("ruff"):
        bad_py.write_text("x = undefined_var\n")
        stop_res = agent_hook.handle_agy_stop({"continuationActive": False, "cwd": str(repo)}, root=repo)
        assert stop_res.get("decision") == "continue" and "ruff failed" in stop_res.get("reason", ""), stop_res
        bad_py.write_text("x = 2\n")
        assert agent_hook.handle_agy_stop({"continuationActive": False, "cwd": str(repo)}, root=repo) == {}

    with mock.patch("sys.stdin", io.StringIO('{"toolCall":{"args":{"CommandLine":"git commit --no-verify"}}}')):
        assert agent_hook.main(["--agy-pre-tool"]) == 0
    with mock.patch("sys.stdin", io.StringIO('{"continuationActive":true}')):
        assert agent_hook.main(["--agy-stop"]) == 0
    with mock.patch("sys.stdin", io.StringIO('{"tool_input":{"command":"git push --no-verify"}}')):
        assert agent_hook.main(["--claude-pre-bash"]) == 2
    with mock.patch("sys.stdin", io.StringIO('{"tool_input":{"file_path":""}}')):
        assert agent_hook.main(["--claude-post-edit"]) == 0

# 12. Committed hook config files are valid JSON and Claude Code hooks use $CLAUDE_PROJECT_DIR
agy_hooks = json.loads((ROOT / ".agents" / "hooks.json").read_text())
assert "greenlight-quality-guards" in agy_hooks
claude_settings = json.loads((ROOT / ".claude" / "settings.json").read_text())
for event in ("PreToolUse", "PostToolUse"):
    cmds = [h["command"] for grp in claude_settings["hooks"][event] for h in grp["hooks"]]
    assert cmds and all("$CLAUDE_PROJECT_DIR" in c for c in cmds), cmds

# 12b. This repo's pure core is clean, and no exemption outlives the module it names
assert check_safety.check_pure_core_effects(ROOT) == []
for _module in check_safety.EFFECT_MODULES | {m for m, _ in check_safety.PURE_CORE_IMPORT_EXEMPT}:
    assert (ROOT / "scripts" / f"{_module.replace('.', '/')}.py").is_file(), f"stale pure-core exemption: {_module}"

# 12c. check_css_ring_outline catches invalid outline/border: ... var(--ds-ring) / var(--ring) (incl. multiline & fallback)
with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    make_clean_repo(root)
    (root / "app" / "diff.js").write_text(
        ".gldiff button:focus-visible{\n  outline:\n    2px solid var(--ds-ring, #fff)\n}\n"
        ".gldiff input:focus-visible{border-color:var(--ds-ring)}\n"
        ".gldiff a:focus-visible{border-top-color:var(--ds-ring);border-inline-start:2px solid var(--ring)}\n"
    )
    (root / "app" / "dashboard.html").write_text(
        '<!doctype html><meta http-equiv="Content-Security-Policy" content="default-src \'self\'">'
        "<style>.x:focus-visible{outline:2px solid var(--ring)}.ok:focus-visible{box-shadow:var(--ds-ring);outline:2px solid var(--ds-accent-ring)}</style>\n"
    )
    ring_errs = check_safety.check_css_ring_outline(root)
    assert len(ring_errs) == 5, ring_errs
    assert any("diff.js:2:" in e for e in ring_errs), ring_errs
    assert any("diff.js:5:" in e for e in ring_errs), ring_errs
    assert sum("diff.js:6:" in e for e in ring_errs) == 2, ring_errs
    assert any("dashboard.html:1:" in e for e in ring_errs), ring_errs
assert check_safety.check_css_ring_outline(ROOT) == []

print("ok  test_check_safety.py passed")
