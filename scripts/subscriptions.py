"""Credential locations and stable cache keys for a harness's subscriptions."""
import contextlib
import os
import re
from pathlib import Path

from _gl import config_store as _gl_config_store

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")
DIRECTORY = {"claude": ("config_dir", "CLAUDE_CONFIG_DIR"), "codex": ("home", "CODEX_HOME")}


class ConfigError(ValueError):
    """config.json's `subscriptions` can't be used. Scripts print the message alone (diag.install): it's yours to fix."""


def for_harness(name):
    """Configured subscriptions, or the one implicit legacy login."""
    harnesses = _gl_config_store.active_config().get("harnesses") or {}
    entry = (harnesses.get(name) or {}) if isinstance(harnesses, dict) else None
    if not isinstance(entry, dict):
        raise ConfigError("config.json: harnesses must hold an object for each agent")
    config = entry.get("subscriptions")
    if config is None:
        return [{"id": "default", "label": "Default"}]
    if name not in DIRECTORY or not isinstance(config, list) or not config:
        raise ConfigError(f"config.json: harnesses.{name}.subscriptions must be a non-empty list of claude or codex logins")
    ids = set()
    result = []
    field, _ = DIRECTORY[name]
    for item in config:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not ID_RE.fullmatch(item["id"]) or item["id"] == "default":
            raise ConfigError(f"config.json: every entry in harnesses.{name}.subscriptions needs an id of letters, digits, - or _, "
                              "other than default")
        if item["id"] in ids:
            raise ConfigError(f"config.json: harnesses.{name}.subscriptions has a duplicate id: {item['id']}")
        location = item.get(field)
        if not isinstance(location, str) or not location.strip() or "\0" in location or not (Path(location).is_absolute() or location.startswith("~/")):
            raise ConfigError(f"config.json: subscription {name}:{item['id']} needs an absolute or ~/ {field}")
        ids.add(item["id"])
        result.append({"id": item["id"], "label": item.get("label") or item["id"], field: location})
    return result


def key(name, sub="default"):
    return name if sub == "default" else f"{name}#{sub}"


def legacy_subscription(name, location=None):
    """Profile using the credentials inherited by an unmarked, pre-profile pane, if unique."""
    field_var = DIRECTORY.get(name)
    if field_var is None:
        return None
    field, _ = field_var
    legacy = os.path.realpath(os.path.expanduser(location or Path.home() / f".{name}"))
    matches = [s["id"] for s in for_harness(name)
               if s.get(field) and os.path.realpath(os.path.expanduser(s[field])) == legacy]
    return matches[0] if len(matches) == 1 else None


def split(keyed):
    name, sep, sub = keyed.partition("#")
    return name, sub if sep else "default"


def directory(name, sub="default"):
    """A configured subscription's credential directory, else None. Links stay as written: Claude names its macOS
    Keychain item after this exact string (usage.claude_service), so resolving one would point at another login."""
    if name not in DIRECTORY:
        return None
    item = next((s for s in for_harness(name) if s["id"] == sub), None)
    if item is None:
        raise ValueError(f"unknown subscription {name}:{sub}")
    location = item.get(DIRECTORY[name][0])
    return str(Path(os.path.expanduser(location))) if location else None


def is_default(name, location):
    """Whether a directory is the one the CLI uses when its variable isn't set."""
    return os.path.realpath(location) == os.path.realpath(Path.home() / f".{name}")


def environment(name, sub="default"):
    """What a run under this subscription adds to its environment; the implicit login adds nothing, and neither does one
    at the CLI's own default directory: that one runs with the variable unset (unset()). Naming ~/.claude makes Claude look
    for its state in ~/.claude/.claude.json instead of ~/.claude.json and open its first-run setup, and Claude counts a
    variable that is set at all, even empty, as moved."""
    location = directory(name, sub)
    return {DIRECTORY[name][1]: location} if location and not is_default(name, location) else {}


def unset(name, sub="default"):
    """Variables a run under this subscription must not inherit: the directory variable of a login at the CLI's own default
    directory, so an inherited value can't send it to another login."""
    location = directory(name, sub)
    return [DIRECTORY[name][1]] if location and is_default(name, location) else []


def child_env(base, name, sub="default"):
    """base (os.environ or a copy) for a process under this subscription: its directory set, or the variable removed."""
    env = {**base, **environment(name, sub)}
    for var in unset(name, sub):
        env.pop(var, None)
    return env


def directories(name):
    """Every directory this harness keeps sessions in: the inherited login's first, then each configured one. For readers,
    which must outlive a config.json mistake (a launch fails on it instead)."""
    found = [Path(os.environ.get(DIRECTORY[name][1]) or Path.home() / f".{name}")]
    with contextlib.suppress(ConfigError):
        found += [Path(d) for s in for_harness(name) if (d := directory(name, s["id"]))]
    out: dict[str, Path] = {}
    for d in found:
        out.setdefault(os.path.realpath(d), d)  # not Path.resolve: it raises on a link that loops
    return list(out.values())


def transcripts(name):
    """The folders this harness keeps sessions in, each once: logins may share one through a link."""
    folders = [d / {"claude": "projects", "codex": "sessions"}[name] for d in directories(name)]
    return list({os.path.realpath(f): f for f in reversed(folders)}.values())[::-1]


def expand_order(order):
    """Try each subscription of a routed harness before the next harness. An ADE's name for it (claude-code) is that
    harness's logins too; with none listed it stays as routed."""
    import harness  # noqa: PLC0415 - it imports this module

    out = []
    for name, model in order:
        canon = harness.canonical(name)
        subs = for_harness(canon)
        out += [(name, model)] if subs == [{"id": "default", "label": "Default"}] else [(key(canon, s["id"]), model) for s in subs]
    return list(dict.fromkeys(out))  # claude-code beside claude: each login once


def label(keyed):
    name, sub = split(keyed)
    item = next((s for s in for_harness(name) if s["id"] == sub), None)
    return f"{name} ({item['label']})" if item and sub != "default" else name
