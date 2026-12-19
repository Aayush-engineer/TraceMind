"""Optional capture of the conversation behind an LLM call, so `tracemind replay` can ask a
candidate model exactly what your app asked.

Off by default. System prompts and chat history are more sensitive than a single question,
so you opt in with `TraceMind(..., capture_messages=True)` or TRACEMIND_CAPTURE_MESSAGES=true.
PII redaction (`redact_pii`) is applied to everything stored, and `mask_inputs=True` turns
capture off. Only plain text is kept; tool calls, tool results and images are skipped and the
span is flagged `lossy` so replay can say so.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional

logger = logging.getLogger("tracemind")

MAX_MESSAGES = 20
MAX_MESSAGE_CHARS = 4_000
MAX_TOTAL_CHARS = 24_000
MAX_SYSTEM_CHARS = 6_000

_TEXT_TYPES = ("text", "input_text", "output_text")


def env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "yes", "on")


def _get(obj: Any, key: str):
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)


def _text(content: Any) -> tuple[str, bool]:
    """(plain text, lossy). Lossy means something that is not text was left out."""
    if content is None:
        return "", False
    if isinstance(content, str):
        return content, False
    if isinstance(content, (list, tuple)):
        parts, lossy = [], False
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif _get(block, "type") in _TEXT_TYPES and isinstance(_get(block, "text"), str):
                parts.append(_get(block, "text"))
            else:
                lossy = True
        return "\n".join(parts), lossy
    return "", True


def build_conversation(messages: Any, system: Any = "",
                       redact: Optional[Callable[[str], str]] = None) -> Optional[dict]:
    """The dict stored under metadata["conversation"], or None. Never raises."""
    try:
        sys_parts: list[str] = []
        sys_text, sys_lossy = _text(system)
        if sys_text.strip():
            sys_parts.append(sys_text.strip())
        lossy = sys_lossy
        truncated = False
        out: list[dict] = []
        for m in (messages or []):
            role = _get(m, "role")
            text, l = _text(_get(m, "content"))
            lossy = lossy or l
            if role in ("system", "developer"):
                if text.strip() and not (isinstance(system, str) and system.strip()):
                    sys_parts.append(text.strip())
                continue
            if role not in ("user", "assistant"):
                lossy = True                      # tool / function results
                continue
            if role == "assistant" and _get(m, "tool_calls"):
                lossy = True
            text = text.strip()
            if not text:
                continue
            if len(text) > MAX_MESSAGE_CHARS:
                text, truncated = text[:MAX_MESSAGE_CHARS], True
            out.append({"role": role, "content": text})
        if len(out) > MAX_MESSAGES:
            out, truncated = out[-MAX_MESSAGES:], True
        while len(out) > 1 and sum(len(x["content"]) for x in out) > MAX_TOTAL_CHARS:
            out.pop(0)
            truncated = True
        if not out:
            return None
        system_text = "\n\n".join(sys_parts)
        if len(system_text) > MAX_SYSTEM_CHARS:
            system_text, truncated = system_text[:MAX_SYSTEM_CHARS], True
        if redact:
            system_text = redact(system_text)
            out = [{"role": x["role"], "content": redact(x["content"])} for x in out]
        return {"v": 1, "system": system_text, "messages": out, "truncated": truncated, "lossy": lossy}
    except Exception as exc:                       # observability must never break the app
        logger.debug("TraceMind: could not capture conversation: %s", exc)
        return None


def conversation_meta(tm: Any, messages: Any, system: Any = "") -> dict:
    """{"conversation": {...}} to merge into span metadata, or {} when capture is off."""
    try:
        fn = getattr(tm, "_conversation_meta", None)
        res = fn(messages, system) if callable(fn) else {}
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}
