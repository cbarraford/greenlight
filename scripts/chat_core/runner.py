"""Streaming runner helpers, NDJSON event formatting, and image/error sanitization.

Stdlib-only: never imports top-level `scripts/*.py` modules directly. Preserves
the exact NDJSON event schema expected by all Swift and Web callers.
"""
from __future__ import annotations

import contextlib
import json
import math
import re
from dataclasses import dataclass
from typing import Any

IMAGE_REJECTION = re.compile(
    r"(?:\b(?:(?:does not|doesn['’]t) support|(?:cannot|can['’]t|could not|unable to) process|unsupported|invalid|"
    r"corrupt(?:ed)?|failed to decode|not (?:represent )?a valid) (?:base64 |input )?images?\b"
    r"(?! (?:models?|generation|tags?|names?|sizes?)\b)"
    r"|\bimages?(?: inputs?| data| format)?(?: is| are)? (?:invalid|unsupported|not supported|not valid|"
    r"corrupt(?:ed)?|could not be processed)\b)",
    re.I,
)


@dataclass
class ChatRequest:
    """Normalized chat turn parameters handed to candidate execution."""

    text: str
    prompt: str
    compact: bool
    verbose: bool
    approve: list[str]
    always: bool
    files: list[str]
    stored: list[str]
    images: list[str]
    orig_text: str
    reservation: Any
    answer: Any
    seen: Any
    needs_rule_approval: bool
    board_text: str


@dataclass
class ChatAttempt:
    """Outcome of one provider/model attempt during a chat turn."""

    engine: str
    model: Any
    subscription: str
    norm: Any
    new_sid: str | None
    err: str | None
    seen: Any


def extract_sid(d: dict[str, Any], prev_sid: str | None) -> str | None:
    """Extract a harness session/conversation id from a stream event dict."""
    raw_init, raw_res = d.get("init"), d.get("result")
    init: dict[str, Any] = raw_init if isinstance(raw_init, dict) else {}
    result: dict[str, Any] = raw_res if isinstance(raw_res, dict) else {}
    return (
        d.get("conversation_id")
        or init.get("conversation_id")
        or result.get("conversation_id")
        or d.get("session_id")
        or d.get("thread_id")
        or d.get("sessionID")
        or (d.get("id") if d.get("type") == "session" else None)
        or prev_sid
    )


def reason_text(error: Any) -> str:
    """Flatten an error object/list/scalar into a single searchable reason string."""
    if isinstance(error, dict | list):
        vals = error.values() if isinstance(error, dict) else error
        return " ".join("; ".join(filter(None, map(reason_text, vals))).splitlines())
    return str(error or "")


def said_text(error: Any) -> str:
    """Extract the human-readable error message from a CLI error payload."""
    said = [error[k] for k in ("message", "detail") if error.get(k)] if isinstance(error, dict) else []
    return "\n".join(map(reason_text, said)) or reason_text(error)


def image_delta(norm: Any, delta: str, *, image_error: str) -> str:
    """Hold back a potentially split image-rejection marker across streaming deltas."""
    text = norm.image_partial + delta
    norm.image_refused |= norm.image_marker in text
    text = text.replace(norm.image_marker, image_error)
    norm.image_partial = ""
    start = text.rfind("[")
    if start >= 0 and norm.image_marker.startswith(text[start:]):
        norm.image_partial = text[start:]
        return text[:start]
    return text


def clean_error_event(
    norm: Any,
    engine: str,
    event: dict[str, Any],
    *,
    chat_dir: str,
    without_paths_fn: Any,
) -> dict[str, Any]:
    """Sanitize a harness error event on an image turn without leaking local paths."""
    if engine == "codex" and event.get("type") == "turn.failed":
        norm.error = reason_text(event.get("error"))
        return {**event, "error": said_text(event.get("error"))}
    if event.get("event" if engine == "agy" else "type") != "error":
        return event
    error = event.get("message") or (event.get("error") if engine == "agy" else "")
    said = said_text(error)
    if engine == "agy":
        return {**event, "message": without_paths_fn(chat_dir, said, norm.stored) or "agy error"}
    if said.startswith("Reconnecting"):
        said = without_paths_fn(chat_dir, said, norm.stored)
        said = said if said.startswith("Reconnecting") else "Reconnecting"
    else:
        norm.error = reason_text(error)
    return {**event, "message": said}


def step_id(value: Any) -> str | None:
    """Normalize a tool/step ID to a canonical hashable string (or None)."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return str(int(value))
    if isinstance(value, dict | list):
        with contextlib.suppress(TypeError, ValueError, RecursionError):
            return json.dumps(value, sort_keys=True, ensure_ascii=False)
    return str(value)


def mask_attachment_events(
    raw: list[dict[str, Any]],
    hiding: bool,
    needles: Any,
    private: set[str | None],
    *,
    chat_dir: str,
    mentions_fn: Any,
    hide_fn: Any,
    hidden_text: str,
) -> None:
    """Mask attachment paths and hidden step outputs in-place before emitting events."""
    for e in raw:
        key = step_id(e.get("id"))
        if hiding and e["e"] == "step" and mentions_fn(chat_dir, e):
            private.add(key)
        elif hiding and e["e"] == "step_done" and key in private:
            e["out"] = hidden_text
            e.pop("full", None)
            e.pop("screens", None)
        if hiding and e["e"] in ("step", "step_done", "plan"):
            hide_fn(chat_dir, e, needles)


def agent_title(a: dict[str, Any], *, short_fn: Any) -> str:
    """An agent's one-line task: its title, else its prompt without the paste wrapper or `/goal` prefix."""
    t = a.get("taskTitle") or a.get("displayName") or a.get("prompt") or ""
    t = re.sub(r"</?pasted_content[^>]*>", "", t).strip()
    t = re.sub(r"^/goal\s+", "", t)
    return str(short_fn(t.split("\n")[0], 300) or "Agent")


def event_ended(events_text: str) -> bool:
    """True when an NDJSON turn log already contains a terminal `done` event."""
    for line in events_text.splitlines():
        try:
            if json.loads(line).get("e") == "done":
                return True
        except ValueError:
            continue
    return False


__all__ = [
    "IMAGE_REJECTION",
    "ChatAttempt",
    "ChatRequest",
    "agent_title",
    "clean_error_event",
    "event_ended",
    "extract_sid",
    "image_delta",
    "mask_attachment_events",
    "reason_text",
    "said_text",
    "step_id",
]
