"""Pure parsers for Git unified-diff header paths (spaces, trailing TABs, and C-quoted escapes).

Stdlib-only leaf module (Tier 0): must not import any top-level `scripts/*.py` module.
"""
from __future__ import annotations


def split_diff_lines(text: str | None) -> list[str]:
    """Split unified-diff or line-oriented tool output strictly on LF (never CR or Unicode line separators)."""
    return (text or "").split("\n")


_GIT_C_ESCAPES: dict[str, bytes] = {
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
    "\\": b"\\",
    '"': b'"',
}


def _octal_byte(chars: str) -> int | None:
    if len(chars) == 3 and all("0" <= c <= "7" for c in chars):
        val = int(chars, 8)
        if val <= 0xFF:
            return val
    return None


def _scan_quoted(text: str, start: int) -> int | None:
    """Return index just past the closing quote of a Git C-quoted token at `start`, or None."""
    if start >= len(text) or text[start] != '"':
        return None
    i, n = start + 1, len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == '"':
            return i + 1
        i += 1
    return None


def unquote_git_path(token: str) -> str:
    """Decode a Git C-quoted path token (`"..."`) back to UTF-8; leave unquoted tokens unchanged."""
    if not token.startswith('"') or _scan_quoted(token, 0) != len(token):
        return token
    body = token[1:-1]
    out = bytearray()
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            esc = _GIT_C_ESCAPES.get(body[i + 1])
            if esc is not None:
                out.extend(esc)
                i += 2
                continue
            oct_val = _octal_byte(body[i + 1:i + 4])
            if oct_val is not None:
                out.append(oct_val)
                i += 4
                continue
        out.extend(ch.encode("utf-8"))
        i += 1
    return out.decode("utf-8", errors="replace")


def parse_diff_path(line: str, expected_prefix: str | None = None) -> str | None:
    """Parse a unified-diff `--- ` or `+++ ` header line into its repo-relative path, or None.

    Strips Git's trailing TAB (or unified-diff TAB+timestamp) without trimming legitimate trailing spaces
    in filenames, and decodes Git C-quoted octal/escape sequences (`+++ "b/..."`).
    When `expected_prefix` is given (e.g. `"a/"` or `"b/"`), returns None unless the unquoted path
    begins with that prefix (so `/dev/null` returns None).
    """
    if not line.startswith(("--- ", "+++ ")):
        return None
    raw = line[4:].split("\t", 1)[0]
    if raw.startswith('"') and _scan_quoted(raw, 0) != len(raw):
        return None
    path = unquote_git_path(raw)
    if path == "/dev/null":
        return None
    if expected_prefix is not None:
        return path[len(expected_prefix):] if path.startswith(expected_prefix) else None
    return path[2:] if path[:2] in ("a/", "b/") else path


def _strip_prefix(token: str, prefix: str) -> str | None:
    decoded = unquote_git_path(token)
    return decoded[len(prefix):] if decoded.startswith(prefix) else None


def parse_diff_git_paths(line: str) -> tuple[str | None, str | None]:
    """Parse `(old_path, new_path)` from a `diff --git <a_tok> <b_tok>` header line."""
    if not line.startswith("diff --git "):
        return None, None
    raw = line[len("diff --git "):]
    if raw.startswith('"'):
        end = _scan_quoted(raw, 0)
        if end is None or end + 1 >= len(raw) or raw[end] != " ":
            return None, None
        right = raw[end + 1:]
        if right.startswith('"') and _scan_quoted(right, 0) != len(right):
            return None, None
        return _strip_prefix(raw[:end], "a/"), _strip_prefix(right, "b/")
    if raw.endswith('"'):
        idx = raw.rfind(' "b/')
        while idx != -1:
            if _scan_quoted(raw, idx + 1) == len(raw):
                return _strip_prefix(raw[:idx], "a/"), _strip_prefix(raw[idx + 1:], "b/")
            idx = raw.rfind(' "b/', 0, idx)
        return None, None
    if raw.startswith("a/") and len(raw) >= 7 and len(raw) % 2 == 1:
        mid = (len(raw) - 1) // 2
        if raw[mid:mid + 3] == " b/" and raw[2:mid] == raw[mid + 3:]:
            return raw[2:mid], raw[2:mid]
    if " b/" in raw:
        left, right = raw.rsplit(" b/", 1)
        return (left[2:] if left.startswith("a/") else None), right
    return None, None
