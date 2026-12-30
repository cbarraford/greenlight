"""Deterministic secret & PII redaction patterns shared by `audit.py` and `diag.py`.

Stdlib-only leaf module (Tier 0): must not import any sibling `scripts/*.py` module.
"""
from __future__ import annotations

import re

_CREDENTIAL_NAME = r"(?:password|passwd|secret|api[_-]?key|access[_-]?token)"
# Intake has already normalized the text and may have removed a word boundary or closing quote.
CLIPPED_CREDENTIAL_RE = re.compile(rf"""(?is){_CREDENTIAL_NAME}\s*[:=]\s*(?:"(?:[^"\\]|\\.)*|'(?:[^'\\]|\\.)*)\Z""")

# A credential shape in outbound text blocks whatever the model says. Kept tight: a false hit stops an unattended run.
SECRET_RES = [
    (re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----"), "a private key"),
    (re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/-]{20,}={0,2}\b"), "a bearer credential"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "a JWT credential"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})\b"), "a GitHub token"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), "a GitLab token"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "an AWS access key"),
    (re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{32,}\b"), "an API secret key"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{20,}\b"), "a Slack token"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "a Google API key"),
    (
        re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|amqps?|https?)://[^\s/@:'\"?]+:[^\s/@'\"?#]+@[^\s/'\"?#]+"),
        "a credentialed connection URL",
    ),
    (
        re.compile(rf"(?i)\b{_CREDENTIAL_NAME}\b\s*[:=]\s*['\"][^'\"\s]{{12,}}['\"]"),
        "a hard-coded credential",
    ),
]
PRIVATE_KEY_BLOCK_RE = re.compile(r"-----BEGIN (?P<label>(?:[A-Z ]+ )?PRIVATE KEY)-----.*?-----END (?P=label)-----", re.S)
PRIVATE_KEY_OPEN_RE = re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----.*", re.S)

# Complete values that are published examples. Substrings such as "test" inside an otherwise valid token are NOT safe.
EXAMPLE_VALUES = {"AKIAIOSFODNN7EXAMPLE", 'password = "test-password-123"'}

EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
PHONE_RE = re.compile(r"(?<!\w)(?:\+?1[-. ]?)?(?:\([2-9]\d{2}\)|[2-9]\d{2})[-. ]?[2-9]\d{2}[-. ]?\d{4}\b")
PHONE_GATE_RE = re.compile(
    r"(?<![\w.])(?<!\d:)(?:\+?1[-. ]?)?(?:\([2-9]\d{2}\)|[2-9]\d{2})[-. ]?[2-9]\d{2}[-. ]?\d{4}\b(?![.:]\d)"
)
HOME_RE = re.compile(r"(/(?:home|Users)/|[A-Za-z]:\\+Users\\+)[^/\\\s]+", re.I)
PERSONAL_RES = ((EMAIL_RE, "an email address"), (PHONE_RE, "a phone number"), (HOME_RE, "a home-directory username"))
GATE_PERSONAL_RES = ((EMAIL_RE, "an email address"), (PHONE_GATE_RE, "a phone number"), (HOME_RE, "a home-directory username"))
PUBLIC_EMAIL_DOMAINS = {"example.com", "example.net", "example.org"}
ROLE_LOCALS = {"noreply", "no-reply", "donotreply", "do-not-reply", "devs"}


def public_email(addr: str) -> bool:
    """True for an address that isn't anyone's personal data: a documentation domain or role/team address."""
    local, _, domain = addr.rpartition("@")
    return domain.lower() in PUBLIC_EMAIL_DOMAINS or local.lower() in ROLE_LOCALS


def unclosed_private_key(text: str | None) -> bool:
    return bool(PRIVATE_KEY_OPEN_RE.search(PRIVATE_KEY_BLOCK_RE.sub("", text or "")))


# Normalization can join a credential to adjacent words, removing the boundaries used for scanning.
_JOINED_SECRETS = [re.compile(rx.pattern.replace(r"\b", ""), rx.flags) for rx, _ in SECRET_RES]


def redact_secrets(text: str, *, joined: bool = False) -> str:
    text = PRIVATE_KEY_BLOCK_RE.sub("[private key redacted]", text)
    text = PRIVATE_KEY_OPEN_RE.sub("[private key redacted]", text)
    for rx in _JOINED_SECRETS if joined else (pattern for pattern, _ in SECRET_RES):
        text = rx.sub(lambda m: m[0][:4] + "…" if len(m[0]) > 8 else "…", text)
    return text


# What a model quotes is often cut short, unquoted or JSON: a credential's name with any value after it, a token's prefix with
# any tail, a login in a URL, or any long run of letters and digits.
_QUOTED_ASSIGN = r"[\"'`\]\\]*\s*(?::=|=>|[:=])\s*"
_QUOTED_NAME_RE = re.compile(
    r"(?i)(?:password|passwd|passphrase|pwd|secret|token|credentials?|(?:api|access|private|auth|signing|encryption)[_-]?key)[\w-]*" + _QUOTED_ASSIGN
    + r"|\bauthorization" + _QUOTED_ASSIGN + r"[\"'`\\]*(?:bearer|basic)\s+"
    # without the header's name, only what looks random: not "basic authentication", "Basic JavaScript" or an email address.
    # Capitals that don't each start a word (`dXNlcjpw`) look random from 8 letters, any mix of cases from 12
    r"|\b(?:bearer|basic)\s+(?![^\s,;]*@)(?=\S*[\d=]|(?-i:(?=[A-Za-z+/._-]*[a-z][A-Z])(?:[A-Za-z+/._-]{12}|(?![A-Z]?[a-z]+(?:[A-Z][a-z]+)*(?![A-Za-z+/]))[A-Za-z+/]{8})))")
_QUOTED_VALUE_RE = re.compile(r"""\\(["'])(?:\\\\(?:\\.|[^\\])|(?!\\\1).)*|"(?:\\.|[^"\\])*(?:"|\\?$)|'(?:\\.|[^'\\])*(?:'|\\?$)|`[^`]*(?:`|$)|[^\s,;]+""")
_QUOTED_TOKEN_RE = re.compile(
    r"(?:gh[pousr]_|github_pat_|glpat-|xox[abprs]-|AIza|AKIA|ASIA|eyJ|(?<![A-Za-z0-9])sk-)[\w.-]{4,}"
    r"|(?<![\w+=-])(?=[A-Za-z_+=-]*\d)(?=[\d_+=-]*[A-Za-z])[\w+=-]{32,}")
_QUOTED_LOGIN_RE = re.compile(r"(://[^\s/@:]*:)(?!\d{1,5}(?:[/?#\s\"'`,;)]|\.(?:\s|$)|$))[^\s/@]+")


def redact_quoted_secrets(text: str) -> str:
    """Mask all that could be a credential in a short quote shown to a person. Far looser than the gate's own patterns."""
    text = redact_secrets(text, joined=True)
    for m in reversed(list(_QUOTED_NAME_RE.finditer(text))):  # last first: a value can hold another name
        if value := _QUOTED_VALUE_RE.match(text, m.end()):
            text = text[:m.end()] + "…" + text[value.end():]
    text = _QUOTED_LOGIN_RE.sub(r"\1…", text)
    return _QUOTED_TOKEN_RE.sub(lambda m: m[0][:4] + "…", text)


def redact_diff_pii(text: str) -> str:
    """Preserve diff structure for semantic checks without sending personal data in full-diff context."""
    text = EMAIL_RE.sub(lambda m: m[0] if public_email(m[0]) else "[email redacted]", text)
    text = PHONE_RE.sub("[phone redacted]", text)
    return HOME_RE.sub(r"\1[username redacted]", text)
