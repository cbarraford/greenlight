#!/usr/bin/env python3
"""Static safety & security guardrails for Greenlight.

Run locally (`make lint`) and in CI to prevent AI-introduced regressions:
  1. No raw string interpolation inside Swift `evaluateJavaScript(...)` (single-, multi-line, or `#`-delimited).
  2. No stray `UserDefaults.standard` in Swift (must route through `ud` so `--uitest` stays isolated).
  3. No unapproved `shell=True` in Python scripts without `# noqa: S602`.
  4. Content-Security-Policy present in dashboard.html, terminal.html, and stage.html.
  5. `stageWeb` stays handler-less (no WKScriptMessageHandler on untrusted voice stage).
  6. No inline event handlers inside app/*.html (except avatar fallback).
  7. Valid JS syntax across inline `<script>` blocks in app/*.html, `tests/*.cjs` / `tests/*.js` and `scripts/*.cjs`.
  8. No dynamic JS execution (`eval`, `new Function`, `document.write`) or `debugger` in app/*.html.
  9. Design-token zero-drift check: no literal colours, font sizes, radii or shadows in app/*.html (outside the
     generated `ds-tokens` block and `drift-ok` exemptions) or in Swift (outside ThemeBridge.swift and Tokens.swift).
 10. No `@State` / `@Observable` in Swift: SwiftUI macros the Command Line Tools swiftc can't expand (use @StateObject).
 11. Pure-core effect boundaries: every module in `scripts/_gl/`, `scripts/gl_core/` and `scripts/orch/` not listed in
     EFFECT_MODULES may not import process, network or file-lock modules, start or signal a process through `os`, or
     import an effect module or a top-level script.
"""
import ast
import os
import re
import shutil
import sys
from pathlib import Path

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import js_lint  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def swift_files(root=ROOT):
    src_dir = Path(root) / "app" / "Sources"
    if src_dir.is_dir():
        files = sorted([*src_dir.glob("*.swift"), *(Path(root) / "ios").glob("*/*.swift")])  # the Mac app and the iPhone app
        if files:
            return files
    single = Path(root) / "app" / "Greenlight.swift"
    return [single] if single.is_file() else []


def _skip_swift_string(text, i):
    """If a Swift string literal (normal, multiline, or `#`-delimited) starts at `i`, return the index after it."""
    n = len(text)
    hashes = 0
    while i + hashes < n and text[i + hashes] == "#":
        hashes += 1
    if text.startswith('"""', i + hashes):
        delim = '"""' + "#" * hashes
        i += hashes + 3
    elif i + hashes < n and text[i + hashes] == '"':
        delim = '"' + "#" * hashes
        i += hashes + 1
    else:
        return None
    esc = "\\" + "#" * hashes
    while i < n:
        if text.startswith(delim, i):
            return i + len(delim)
        if text.startswith(esc + '"', i) or text.startswith(esc + "\\", i):
            i += len(esc) + 1
            continue
        if text.startswith(esc + "(", i):
            i = _skip_swift_interp(text, i + len(esc) + 1)
            continue
        i += 1
    return n


def _skip_swift_interp(text, i):
    """`i` is just past an interpolation's `(`: return the index after its matching `)`. The code inside can hold
    string literals of its own (`"\\(a ?? "-")"`), whose quotes and parens mustn't end the outer string."""
    n, depth = len(text), 1
    while i < n:
        end = _skip_swift_string(text, i)
        if end is not None:
            i = end
            continue
        if text[i] == "(":
            depth += 1
        elif text[i] == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _extract_swift_call_arg(text, open_paren_idx):
    """Return the argument slice inside `(...)` starting at `open_paren_idx`, respecting Swift string literals."""
    end = _skip_swift_interp(text, open_paren_idx + 1)
    return text[open_paren_idx:end], end


def _has_swift_interp(call_text):
    """Detect any Swift string interpolation (`\\(` or `\\#(`) inside an `evaluateJavaScript(...)` call argument."""
    return bool(re.search(r"\\#*\(", call_text))


_SAFE_ZERO_ARG_EVAL_RE = re.compile(r'^\(\s*"[A-Za-z_$][\w$.]*\(\s*\)"\s*\)$')


def check_swift_eval_js(root=ROOT):
    errs = []
    root = Path(root)
    call_re = re.compile(r"evaluateJavaScript\(")
    for path in swift_files(root):
        text = path.read_text()
        for m in call_re.finditer(text):
            line_start = text.rfind("\n", 0, m.start()) + 1
            if text[line_start:m.start()].lstrip().startswith("//"):
                continue
            call_text, end_idx = _extract_swift_call_arg(text, m.end() - 1)
            line_end = text.find("\n", end_idx)
            tail = text[end_idx : len(text) if line_end == -1 else line_end]
            if "// safety-ok" in (call_text + tail):
                continue
            lineno = text[: m.start()].count("\n") + 1
            if _has_swift_interp(call_text):
                errs.append(f"{path.relative_to(root)}:{lineno}: raw interpolation in evaluateJavaScript (use callJS/callJSRawJSON)")
            elif not _SAFE_ZERO_ARG_EVAL_RE.fullmatch(call_text):
                errs.append(f"{path.relative_to(root)}:{lineno}: raw evaluateJavaScript(...) call (use callJS/callJSRawJSON or mark // safety-ok)")
    return errs


def check_swift_user_defaults(root=ROOT):
    errs = []
    root = Path(root)
    for path in swift_files(root):
        for i, line in enumerate(path.read_text().splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("//") or "UserDefaults.standard" not in line:
                continue
            allowed = (
                (path.name == "Config.swift" and "let ud:" in line)
                or (path.name == "Config.swift" and "removePersistentDomain" in line)  # dropDomain: test domains only
                or (path.name == "App.swift" and "NSWindow Frame" in line)  # AppKit keeps frames there, --uitest or not
            )
            if not allowed:
                errs.append(f"{path.relative_to(root)}:{i}: stray UserDefaults.standard (use `ud` so --uitest stays isolated)")
    return errs


SWIFTUI_MACRO_RE = re.compile(r"@(State|Observable)\b(?!Object)")


def check_swift_macros(root=ROOT):
    """`@State` / `@Observable` are macros in the macOS 27 SDK; the Command Line Tools swiftc can't expand them. ios/ needs Xcode anyway."""
    errs = []
    root = Path(root)
    for path in swift_files(root):
        if path.is_relative_to(root / "ios"):
            continue
        for i, line in enumerate(path.read_text().splitlines(), 1):
            if SWIFTUI_MACRO_RE.search(line.split("//", 1)[0]):
                errs.append(f"{path.relative_to(root)}:{i}: SwiftUI macro (@State/@Observable) breaks the CLT build (use @StateObject)")
    return errs


def _extract_brace_block(text, open_brace_idx):
    """Return the brace-balanced `{...}` slice starting at `open_brace_idx`, respecting Swift string literals."""
    i = open_brace_idx + 1
    n = len(text)
    depth = 1
    while i < n and depth > 0:
        end_str = _skip_swift_string(text, i)
        if end_str is not None:
            i = end_str
            continue
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
        i += 1
    return text[open_brace_idx:i]


# Text match for the WebKit calls that attach a page→app message handler (`add(_:name:)`,
# `add(_:contentWorld:name:)`, `addScriptMessageHandler(_:contentWorld:name:)`) written directly on
# `userContentController`; `addUserScript` stays allowed. Not caught: an aliased controller or a helper the factory calls.
HANDLER_ADD_RE = r"userContentController\s*\.\s*add(?:ScriptMessageHandler)?\s*\("


def check_stage_web_isolated(root=ROOT):
    errs = []
    root = Path(root)
    patterns = (
        ("stageWeb", re.compile(r"lazy var stageWeb\s*:\s*WKWebView\s*=\s*\{")),
        ("StageWebViewFactory", re.compile(r"\benum\s+StageWebViewFactory\s*\{")),
    )
    for path in swift_files(root):
        text = path.read_text()
        for label, pat in patterns:
            for m in pat.finditer(text):
                block = _extract_brace_block(text, m.end() - 1)
                if re.search(HANDLER_ADD_RE, block):
                    errs.append(f"{path.relative_to(root)}: {label} must not attach any WKScriptMessageHandler")
        if re.search(r"\bstageWeb\b[^\n]*" + HANDLER_ADD_RE, text):
            errs.append(f"{path.relative_to(root)}: stageWeb must not attach any WKScriptMessageHandler")
    return errs


def check_python_shell_true(root=ROOT):
    errs = []
    root = Path(root)
    py_files = sorted((root / "scripts").rglob("*.py")) if (root / "scripts").is_dir() else []
    kokoro = root / "app" / "kokoro.py"
    if kokoro.is_file():
        py_files.append(kokoro)
    for path in py_files:
        if path.name == "check_safety.py":
            continue
        for i, line in enumerate(path.read_text().splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("#"):
                continue
            if re.search(r"\bshell\s*=\s*True\b", line) and "noqa: S602" not in line:
                errs.append(f"{path.relative_to(root)}:{i}: unapproved shell=True (use argv list or document `# noqa: S602`)")
            if re.search(r"\bos\.(?:system|popen)\s*\(", line) and "noqa: S605" not in line:
                errs.append(f"{path.relative_to(root)}:{i}: unapproved os.system/os.popen")
    return errs


def check_html_csp_and_handlers(root=ROOT):
    errs = []
    root = Path(root)
    inline_ev = re.compile(r'\bon(?:click|error|load|focus|blur|mouseover|mouseenter)\s*=\s*["\']', re.I)
    for name in ("dashboard.html", "terminal.html", "stage.html"):
        path = root / "app" / name
        if not path.is_file():
            continue
        text = path.read_text()
        m = re.search(r'<meta http-equiv="Content-Security-Policy"\s+content="([^"]+)"', text)
        if not m:
            errs.append(f"{path.relative_to(root)}: missing Content-Security-Policy meta tag")
        elif "'unsafe-eval'" in m.group(1):
            errs.append(f"{path.relative_to(root)}: CSP must not allow 'unsafe-eval'")
        for i, line in enumerate(text.splitlines(), 1):
            cleaned = line.replace('onerror="this.remove()"', "")
            if inline_ev.search(cleaned):
                errs.append(f"{path.relative_to(root)}:{i}: inline HTML event handler detected")
    return errs


def check_js_syntax(root=ROOT):
    """Verify inline <script> blocks in app/*.html and JS test files parse cleanly in a single Node pass."""
    node = shutil.which("node")
    if not node:
        return ["node is required in CI to check JS syntax"] if os.environ.get("CI") == "true" else []
    root = Path(root)
    script_re = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
    items = []
    for name in ("dashboard.html", "terminal.html", "stage.html"):
        path = root / "app" / name
        if not path.is_file():
            continue
        text = path.read_text()
        rel = str(path.relative_to(root))
        for m in script_re.finditer(text):
            attrs, body = m.group(1), m.group(2)
            if re.search(r"\bsrc\s*=", attrs, re.I) or not body.strip():
                continue
            is_module = bool(re.search(r'\btype\s*=\s*["\']module["\']', attrs, re.I))
            line_offset = text[:m.start(2)].count("\n")
            items.append(js_lint.SyntaxItem(rel, path, source=body, line_offset=line_offset, is_module=is_module, is_html=True))
    tests_dir, scripts_dir = root / "tests", root / "scripts"
    js_files = [*tests_dir.glob("*.cjs"), *tests_dir.glob("*.js")] if tests_dir.is_dir() else []
    js_files += list(scripts_dir.glob("*.cjs")) if scripts_dir.is_dir() else []
    items.extend(
        js_lint.SyntaxItem(str(js_path.relative_to(root)), js_path, is_module=js_path.suffix == ".mjs")
        for js_path in sorted(js_files)
    )
    return [
        f"{item.label}: JS syntax error:\n{detail[:400]}"
        for item, detail in js_lint.batch_check_js_syntax(items, node)
    ]


def check_js_unsafe_patterns(root=ROOT):
    """Block dynamic code execution and debugger leftovers inside app/*.html <script> blocks."""
    errs = []
    root = Path(root)
    script_re = re.compile(r"<script\b([^>]*)>(.*?)</script>", re.S | re.I)
    bad_js = re.compile(r"(?<![.$\w])\beval\s*\(|\bnew\s+Function\s*\(|\bdocument\.write\s*\(|\bdebugger\b")
    for name in ("dashboard.html", "terminal.html", "stage.html"):
        path = root / "app" / name
        if not path.is_file():
            continue
        text = path.read_text()
        for m in script_re.finditer(text):
            attrs, body = m.group(1), m.group(2)
            if re.search(r"\bsrc\s*=", attrs, re.I) or not body.strip():
                continue
            base_line = text[:m.start(2)].count("\n")
            for off, line in enumerate(body.splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith("//") or "// safety-ok" in line:
                    continue
                if bad_js.search(line):
                    errs.append(f"{path.relative_to(root)}:{base_line + off}: disallowed dynamic JS or debugger statement")
    return errs


DRIFT_HTML = {
    "colour": r"#(?:[0-9a-fA-F]{8}|[0-9a-fA-F]{6}|[0-9a-fA-F]{3})(?![\w-])|\b(?:rgba?|hsla?|oklch)\(",
    "font_size": r"font-size:\s*[\d.]+px|\bfont:\s*(?:\d{3}\s+)?[\d.]+px",
    "radius": r"border-radius:\s*[\d.]+(?:px|%)",
    # a shadow drawn only with tokens (a hairline, a leading edge, a ring) is fine; one with a literal colour is drift
    "shadow": r"box-shadow:(?![^;}]*var\()\s*(?!none)[^;}]+|drop-shadow\((?![^)]*var\()",
}
DRIFT_SWIFT = {
    "colour": r'"#?(?:[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})"|\bColor\((?:red|white|hue):|(?:NS|UI)Color\((?:srgbRed|red|white|displayP3Red|calibrated\w*|device\w*):',
    "font_size": r"\.system\(size:|\b(?:system|monospacedSystem|monospacedDigitSystem|boldSystem)Font\(ofSize:\s*\d",
    "radius": r"cornerRadius:\s*[\d.]+",
}
DRIFT_SWIFT_EXEMPT = {"ThemeBridge.swift", "Tokens.swift", "Theme.swift"}  # where the tokens, the theme bridge and the iPhone's type roles live
TOKEN_BLOCK = re.compile(r'<style id="ds-tokens">.*?</style><!-- /ds-tokens -->', re.S)
DRIFT_OK_BLOCK = re.compile(r"/\*\s*drift-ok:start\b.*?\*/.*?/\*\s*drift-ok:end\s*\*/", re.S)


def _strip_drift_exempt(text: str) -> str:
    text = DRIFT_OK_BLOCK.sub("", text)
    return "\n".join(line for line in text.splitlines() if "drift-ok" not in line)


def drift_counts(root=ROOT):
    """{file: {kind: count}} of literal design values that bypass the tokens."""
    root = Path(root)
    out = {}
    for page in sorted((root / "app").glob("*.html")):
        text = TOKEN_BLOCK.sub("", page.read_text(encoding="utf-8", errors="replace"), count=1)  # only the generated one
        text = _strip_drift_exempt(text)
        out[str(page.relative_to(root))] = {k: len(re.findall(p, text)) for k, p in DRIFT_HTML.items()}
    for path in swift_files(root):
        if path.name in DRIFT_SWIFT_EXEMPT:
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        out[str(path.relative_to(root))] = {k: len(re.findall(p, text)) for k, p in DRIFT_SWIFT.items()}
    return out


def check_css_ring_outline(root: Path = ROOT) -> list[str]:
    """Fail when CSS passes --ds-ring / --ring (a box-shadow value) to outline/border."""
    errs: list[str] = []
    root = Path(root)
    bad = re.compile(r"\b(?:outline|border)(?:-[a-z]+)*\s*:[^;{}]*var\(\s*--(?:ds-)?ring(?:\s*,|\s*\))", re.S)
    targets = [
        *sorted((root / "app").glob("*.html")),
        root / "app" / "diff.js",
        *sorted((root / "app" / "web" / "shared").glob("*.css")),
    ]
    for path in targets:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for m in bad.finditer(text):
            lineno = text.count("\n", 0, m.start()) + 1
            errs.append(
                f"{path.relative_to(root)}:{lineno}: --ds-ring is a box-shadow value, not an outline/border colour "
                "(use box-shadow:var(--ds-ring) or outline:2px solid var(--ds-accent-ring))"
            )
    return errs


def check_drift(root=ROOT):
    """Fail when any file uses literal design values that bypass the design tokens."""
    errs = []
    for rel, counts in drift_counts(root).items():
        for kind, n in counts.items():
            if n > 0:
                errs.append(f"{rel}: {n} literal {kind} values; use a --ds-* / DS token "
                            "from brand/DESIGN.md instead")
    return errs


def check_gl_layering(root=ROOT):
    """Forbid upward imports from leaf package `scripts/_gl/` to top-level `scripts/*.py` modules."""
    scripts_dir = Path(root) / "scripts"
    gl_dir = scripts_dir / "_gl"
    if not gl_dir.is_dir():
        return []
    top_mods = {p.stem for p in scripts_dir.glob("*.py")}
    errs = []
    for path in sorted(gl_dir.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    mod = a.name.split(".")[0]
                    if mod in top_mods:
                        errs.append(f"{path.relative_to(root)}:{node.lineno}: leaf module `_gl/` must not import `{mod}`")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mod = node.module.split(".")[0]
                if mod in top_mods:
                    errs.append(f"{path.relative_to(root)}:{node.lineno}: leaf module `_gl/` must not import `{mod}`")
    return errs


IMPURE_IO_MODULES: frozenset[str] = frozenset({
    "asyncio", "fcntl", "ftplib", "http", "imaplib", "multiprocessing", "nntplib", "poplib", "posix", "pty", "smtplib", "socket",
    "socketserver", "ssl", "subprocess", "telnetlib", "urllib", "webbrowser", "wsgiref", "xmlrpc",
})
IMPURE_OS_CALL = re.compile(r"(system|popen|lockf|kill|killpg|fork|forkpty|exec[lv]\w*|spawn[lv]\w*|posix_spawnp?)")
PROCESS_POOL = "must not use `ProcessPoolExecutor`"

PURE_CORE_PACKAGES: tuple[str, ...] = ("_gl", "gl_core", "orch")
# The packages' imperative shell: everything else in them is pure core, so a new module is checked unless it's added here.
EFFECT_MODULES: frozenset[str] = frozenset({
    "_gl.apple_common", "_gl.capture_job", "_gl.config_store", "_gl.forge_limit", "_gl.glab_http", "_gl.proc",
    "_gl.quick_http", "_gl.repo_config", "_gl.ssh_util", "_gl.state_io",
    "gl_core.forge", "gl_core.verify_store",
    "orch.phases",
})
# Top-level scripts a pure module may still import, for pure helpers that haven't moved.
PURE_CORE_IMPORT_EXEMPT: frozenset[tuple[str, str]] = frozenset({("orch.planner", "verify_grade")})


def _import_from_targets(node: ast.ImportFrom, package: str) -> list[str]:
    """Dotted names a `from … import …` may load, relative ones resolved against `package` (dotted when nested)."""
    base = node.module or ""
    if node.level:
        parents = package.split(".")
        base = ".".join([*parents[:len(parents) - node.level + 1], *([base] if base else [])])
    return [base, *(f"{base}.{a.name}".lstrip(".") for a in node.names)]


def _pure_core_bindings(tree: ast.AST) -> tuple[set[str], set[str]]:
    """Local names bound to the `os` module, and to `importlib.import_module` / `__import__` (as source text)."""
    os_names: set[str] = set()
    importers = {"__import__"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "os" or (a.name.startswith("os.") and not a.asname):
                    os_names.add(a.asname or "os")
                elif a.name == "importlib" or (a.name.startswith("importlib.") and not a.asname):
                    importers.add(f"{a.asname or 'importlib'}.import_module")
        elif isinstance(node, ast.ImportFrom) and node.module == "importlib":
            importers.update(a.asname or a.name for a in node.names if a.name == "import_module")
    return os_names, importers


def _target_problem(module: str, target: str, scripts: set[str]) -> str:
    """Why pure-core `module` may not load the dotted name `target`; '' when it may."""
    parts = target.removeprefix("scripts.").split(".")
    top = parts[0]
    if ".".join(parts[:3]) in ("concurrent.futures.ProcessPoolExecutor", "concurrent.futures.process"):
        return PROCESS_POOL  # threads are fine: `concurrent.futures` itself stays allowed
    if top in IMPURE_IO_MODULES:
        return f"must not import I/O module `{top}`"
    if effect := next((e for i in range(2, len(parts) + 1) if (e := ".".join(parts[:i])) in EFFECT_MODULES), ""):
        return f"must not import effect module `{effect}`"
    if top in scripts and (module, top) not in PURE_CORE_IMPORT_EXEMPT:
        return f"must not import top-level script `{top}`"
    return ""


def _pure_core_errors(module: str, tree: ast.AST, scripts: set[str]) -> list[tuple[int, str]]:
    """(line, problem) for each effect a pure-core module reaches directly."""
    os_names, importers = _pure_core_bindings(tree)
    errs: set[tuple[int, str]] = set()
    pool_uses: set[tuple[int, str]] = set()  # `x.ProcessPoolExecutor`: an effect once the module loads `concurrent` in any form
    loads_concurrent = False
    for node in ast.walk(tree):
        targets: list[str] = []
        os_attr = ""
        if isinstance(node, ast.Import):
            targets = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            targets = _import_from_targets(node, module.rpartition(".")[0])
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in os_names:
            os_attr = node.attr
        elif isinstance(node, ast.Attribute) and node.attr == "ProcessPoolExecutor":
            pool_uses.add((node.lineno, PROCESS_POOL))
        elif isinstance(node, ast.Call) and ast.unparse(node.func) in importers and node.args:
            arg = node.args[0]
            targets = [arg.value] if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else []
        line = getattr(node, "lineno", 0)
        for name in [*(t[3:] for t in targets if t.startswith("os.")), os_attr]:
            if IMPURE_OS_CALL.fullmatch(name):
                errs.add((line, f"must not use `os.{name}`"))
        loads_concurrent = loads_concurrent or any(t.split(".")[0] == "concurrent" for t in targets)
        for t in targets:
            if why := _target_problem(module, t, scripts):
                errs.add((line, why))
    return sorted(errs | pool_uses if loads_concurrent else errs)


def check_pure_core_effects(root=ROOT):
    """Keep the shared packages' pure modules free of process, network and lock effects, direct or through an import."""
    scripts_dir = Path(root) / "scripts"
    scripts = {p.stem for p in scripts_dir.glob("*.py")}
    errs = []
    for package in PURE_CORE_PACKAGES:
        for path in sorted((scripts_dir / package).rglob("*.py")):
            module = ".".join(path.relative_to(scripts_dir).with_suffix("").parts)
            if module in EFFECT_MODULES:
                continue
            rel = path.relative_to(root)
            try:
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            except SyntaxError as exc:
                errs.append(f"{rel}:{exc.lineno or 1}: syntax error in pure-core module: {exc.msg}")
                continue
            errs.extend(f"{rel}:{line}: pure-core module {why}" for line, why in _pure_core_errors(module, tree, scripts))
    return errs


def run_all(root=ROOT):
    errs = []
    errs.extend(check_swift_eval_js(root))
    errs.extend(check_swift_user_defaults(root))
    errs.extend(check_swift_macros(root))
    errs.extend(check_stage_web_isolated(root))
    errs.extend(check_python_shell_true(root))
    errs.extend(check_gl_layering(root))
    errs.extend(check_pure_core_effects(root))
    errs.extend(check_html_csp_and_handlers(root))
    errs.extend(check_js_syntax(root))
    errs.extend(check_js_unsafe_patterns(root))
    errs.extend(check_css_ring_outline(root))
    errs.extend(check_drift(root))
    return errs


def main():
    errs = run_all(ROOT)
    if errs:
        for e in errs:
            print(f"SAFETY FAIL: {e}", file=sys.stderr)
        sys.exit(1)
    print(f"ok  safety checks passed ({len(swift_files())} Swift file(s), 3 HTML pages, JS syntax, scripts/, drift)")


if __name__ == "__main__":
    main()
