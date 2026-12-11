"""Credential locations and stable cache keys for a harness's subscriptions."""
import os
import re
from pathlib import Path

import greenlight

ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}\Z")
DIRECTORY = {"claude": ("config_dir", "CLAUDE_CONFIG_DIR"), "codex": ("home", "CODEX_HOME")}


def for_harness(name):
    """Configured subscriptions, or the one implicit legacy login."""
    config = ((greenlight.CONFIG.get("harnesses") or {}).get(name) or {}).get("subscriptions")
    if config is None:
        return [{"id": "default", "label": "Default"}]
    if name not in DIRECTORY or not isinstance(config, list) or not config:
        raise ValueError(f"invalid subscriptions for {name}")
    ids = set()
    result = []
    field, _ = DIRECTORY[name]
    for item in config:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not ID_RE.fullmatch(item["id"]) or item["id"] == "default":
            raise ValueError(f"invalid subscription id for {name}")
        if item["id"] in ids:
            raise ValueError(f"duplicate subscription id for {name}")
        location = item.get(field)
        if not isinstance(location, str) or not location.strip() or not (Path(location).is_absolute() or location.startswith("~/")):
            raise ValueError(f"subscription {name}:{item['id']} needs an absolute or ~/ {field}")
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
    legacy = Path(location or Path.home() / f".{name}").expanduser().resolve()
    matches = [s["id"] for s in for_harness(name)
               if s.get(field) and Path(os.path.expanduser(s[field])).resolve() == legacy]
    return matches[0] if len(matches) == 1 else None


def split(keyed):
    name, sep, sub = keyed.partition("#")
    return name, sub if sep else "default"


def environment(name, sub="default"):
    """Only a configured subscription sets a credential directory; the legacy login inherits its environment."""
    field_var = DIRECTORY.get(name)
    if field_var is None:
        return {}
    field, var = field_var
    item = next((s for s in for_harness(name) if s["id"] == sub), None)
    if item is None:
        raise ValueError(f"unknown subscription {name}:{sub}")
    location = item.get(field)
    return {var: str(Path(os.path.expanduser(location)).resolve())} if location else {}


def expand_order(order):
    """Try each subscription of a routed harness before the next harness."""
    return [(key(name, sub["id"]), model) for name, model in order for sub in for_harness(name)]


def label(keyed):
    name, sub = split(keyed)
    item = next((s for s in for_harness(name) if s["id"] == sub), None)
    return f"{name} ({item['label']})" if item and sub != "default" else name
