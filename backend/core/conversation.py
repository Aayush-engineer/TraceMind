"""The conversation behind a trace, so replay can ask a candidate model the way your app did.

SDKs that opt in (`capture_messages=True`) store `metadata["conversation"]` on a span:

    {"v": 1, "system": "...", "messages": [{"role": "user"|"assistant", "content": "..."}],
     "truncated": bool,   # older turns or long messages were cut to stay small
     "lossy": bool}       # tool calls, tool results or images were present and are not stored

Nothing here trusts the client: `clean_conversation` bounds sizes and drops anything that
is not plain text, so a bad or hostile payload cannot bloat the database or break replay.
"""
from __future__ import annotations

from typing import Optional

MAX_MESSAGES = 20
MAX_MESSAGE_CHARS = 4_000
MAX_TOTAL_CHARS = 24_000
MAX_SYSTEM_CHARS = 6_000
ROLES = ("user", "assistant")

# How faithfully a trace can be replayed.
FULL = "full"                # system prompt and history recorded as text
PARTIAL = "partial"          # recorded, but cut short or tool/image parts were left out
SINGLE = "single_message"    # nothing recorded: only the last user message exists


def clean_conversation(conv) -> Optional[dict]:
    """Validate and bound a conversation sent by a client. Returns None if nothing usable."""
    if not isinstance(conv, dict) or not isinstance(conv.get("messages"), list):
        return None
    msgs: list[dict] = []
    truncated = bool(conv.get("truncated"))
    for m in conv["messages"]:
        if not isinstance(m, dict) or m.get("role") not in ROLES or not isinstance(m.get("content"), str):
            continue
        text = m["content"].strip()
        if not text:
            continue
        if len(text) > MAX_MESSAGE_CHARS:
            text, truncated = text[:MAX_MESSAGE_CHARS], True
        msgs.append({"role": m["role"], "content": text})
    if len(msgs) > MAX_MESSAGES:
        msgs, truncated = msgs[-MAX_MESSAGES:], True
    while len(msgs) > 1 and sum(len(m["content"]) for m in msgs) > MAX_TOTAL_CHARS:
        msgs.pop(0)
        truncated = True
    if not msgs:
        return None
    system = conv.get("system") if isinstance(conv.get("system"), str) else ""
    if len(system) > MAX_SYSTEM_CHARS:
        system, truncated = system[:MAX_SYSTEM_CHARS], True
    return {"v": 1, "system": system, "messages": msgs, "truncated": truncated,
            "lossy": bool(conv.get("lossy"))}


def chat_messages(conv: Optional[dict], fallback_input: str) -> tuple[list[dict], str, str]:
    """(messages, system prompt, fidelity) to send to the candidate model for one trace.

    Falls back to the single recorded user message when the conversation is missing or does
    not end with a user turn. History is normalised to what every provider accepts: it starts
    with a user message and roles alternate (Anthropic rejects anything else).
    """
    conv = clean_conversation(conv)
    if conv:
        msgs: list[dict] = []
        for m in conv["messages"]:
            if not msgs and m["role"] != "user":
                continue                              # cannot start with an assistant turn
            if msgs and msgs[-1]["role"] == m["role"]:
                msgs[-1] = {"role": m["role"], "content": msgs[-1]["content"] + "\n\n" + m["content"]}
            else:
                msgs.append(dict(m))
        if msgs and msgs[-1]["role"] == "user":
            fidelity = PARTIAL if (conv["truncated"] or conv["lossy"]) else FULL
            return msgs, conv["system"], fidelity
    return [{"role": "user", "content": fallback_input}], "", SINGLE


def judge_input(last_input: str, messages: list[dict], system: str, fidelity: str) -> str:
    """What the judge reads as 'the question'. For a single message that is just the input.
    For a conversation it adds the last few earlier turns (and a slice of the system prompt),
    so a follow-up like "what about the price?" can be judged. Old and new answers get the
    same text, so the comparison stays fair."""
    if fidelity == SINGLE:
        return last_input
    parts: list[str] = []
    if system.strip():
        parts.append("The assistant was instructed (excerpt): " + system.strip()[:500])
    earlier = messages[:-1][-4:]
    if earlier:
        parts.append("Earlier in the conversation:\n" + "\n".join(
            f"{'User' if m['role'] == 'user' else 'Assistant'}: {m['content'][:500]}" for m in earlier))
    parts.append("Latest user message:\n" + last_input)
    return "\n\n".join(parts)
