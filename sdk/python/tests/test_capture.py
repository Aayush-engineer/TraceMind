"""Opt-in capture of the conversation behind an LLM call (for faithful replay)."""
import pytest

from tracemind import TraceMind
from tracemind.capture import build_conversation


def make_tm(**kw):
    tm = TraceMind(api_key="k", project="p", base_url="http://127.0.0.1:9", flush_interval=3600, **kw)
    tm._buffer.clear()
    tm._flush_unsafe = lambda *a, **k: None          # never touch the network
    return tm


class FakeOpenAI:
    def __init__(self, fail=False):
        self.calls = []
        outer = self

        class Completions:
            def create(self, **kw):
                outer.calls.append(kw)
                if fail:
                    raise RuntimeError("boom")

                class R:
                    class U:
                        prompt_tokens, completion_tokens = 10, 2
                    usage = U()
                    class C:
                        finish_reason = "stop"
                        class M:
                            content = "5 days"
                        message = M()
                    choices = [C()]
                return R()

        class Chat:
            completions = Completions()
        self.chat = Chat()


MSGS = [{"role": "system", "content": "You are the store bot."},
        {"role": "user", "content": "Do you ship to India?"},
        {"role": "assistant", "content": "Yes."},
        {"role": "user", "content": "How long does it take?"}]


# ── build_conversation ───────────────────────────────────────────────────────

def test_system_message_moves_to_system_and_history_is_kept():
    c = build_conversation(MSGS)
    assert c["system"] == "You are the store bot." and not c["lossy"] and not c["truncated"]
    assert [m["role"] for m in c["messages"]] == ["user", "assistant", "user"]


def test_explicit_system_argument_wins_and_blocks_are_flattened():
    c = build_conversation([{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
                           system=[{"type": "text", "text": "Be brief."}])
    assert c["system"] == "Be brief." and c["messages"][0]["content"] == "hi" and not c["lossy"]


def test_tool_calls_tool_results_and_images_mark_the_span_lossy():
    c = build_conversation([{"role": "user", "content": [{"type": "text", "text": "what is this"},
                                                          {"type": "image_url", "image_url": {"url": "x"}}]},
                            {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
                            {"role": "tool", "content": "42"},
                            {"role": "user", "content": "thanks"}])
    assert c["lossy"] and [m["content"] for m in c["messages"]] == ["what is this", "thanks"]


def test_long_conversations_are_bounded_and_flagged():
    msgs = [{"role": "user" if i % 2 == 0 else "assistant", "content": "x" * 9_000} for i in range(60)]
    c = build_conversation(msgs, system="s" * 50_000)
    assert c["truncated"] and len(c["messages"]) <= 20 and len(c["system"]) <= 6_000
    assert sum(len(m["content"]) for m in c["messages"]) <= 24_000


def test_never_raises_on_odd_input():
    for bad in (None, 5, object(), [object()], [{"role": "user", "content": 12}], [None]):
        build_conversation(bad)                      # must not raise
    assert build_conversation([]) is None


# ── on the client ────────────────────────────────────────────────────────────

def test_off_by_default_and_nothing_is_stored():
    tm = make_tm()
    FakeClient = tm.wrapOpenAI(FakeOpenAI())
    FakeClient.chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert "conversation" not in tm._buffer[0]["metadata"]
    assert tm._buffer[0]["input"] == "How long does it take?"


def test_on_via_argument_stores_it_on_success_and_error_spans():
    tm = make_tm(capture_messages=True)
    tm.wrapOpenAI(FakeOpenAI()).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    meta = tm._buffer[0]["metadata"]
    assert meta["conversation"]["system"] == "You are the store bot." and len(meta["conversation"]["messages"]) == 3

    tm2 = make_tm(capture_messages=True)
    with pytest.raises(RuntimeError):
        tm2.wrapOpenAI(FakeOpenAI(fail=True)).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert tm2._buffer[0]["status"] == "error" and "conversation" in tm2._buffer[0]["metadata"]


def test_on_via_environment(monkeypatch):
    monkeypatch.setenv("TRACEMIND_CAPTURE_MESSAGES", "true")
    tm = make_tm()
    tm.wrapOpenAI(FakeOpenAI()).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert "conversation" in tm._buffer[0]["metadata"]


def test_explicit_false_beats_the_environment(monkeypatch):
    monkeypatch.setenv("TRACEMIND_CAPTURE_MESSAGES", "true")
    tm = make_tm(capture_messages=False)
    tm.wrapOpenAI(FakeOpenAI()).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert "conversation" not in tm._buffer[0]["metadata"]


def test_mask_inputs_turns_capture_off():
    tm = make_tm(capture_messages=True, mask_inputs=True)
    tm.wrapOpenAI(FakeOpenAI()).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert "conversation" not in tm._buffer[0]["metadata"]


def test_pii_redaction_applies_to_what_is_stored():
    tm = make_tm(capture_messages=True, redact_pii=True)
    msgs = [{"role": "system", "content": "Escalate to ops@example.com"},
            {"role": "user", "content": "my email is jane@example.com"}]
    tm.wrapOpenAI(FakeOpenAI()).chat.completions.create(model="gpt-4o-mini", messages=msgs)
    conv = tm._buffer[0]["metadata"]["conversation"]
    assert "example.com" not in conv["system"] and "example.com" not in conv["messages"][0]["content"]


def test_the_request_to_openai_is_never_modified():
    tm = make_tm(capture_messages=True)
    fake = FakeOpenAI()
    original = [dict(m) for m in MSGS]
    tm.wrapOpenAI(fake).chat.completions.create(model="gpt-4o-mini", messages=MSGS)
    assert fake.calls[0]["messages"] == original


# ── Anthropic wrapper ────────────────────────────────────────────────────────

class FakeAnthropic:
    def __init__(self):
        self.calls = []
        outer = self

        class Messages:
            def create(self, **kw):
                outer.calls.append(kw)

                class R:
                    stop_reason = "end_turn"
                    class U:
                        input_tokens, output_tokens = 12, 3
                    usage = U()
                    class B:
                        text = "5 days"
                    content = [B()]
                return R()
        self.messages = Messages()


def test_anthropic_wrapper_captures_system_and_history():
    tm = make_tm(capture_messages=True)
    msgs = [{"role": "user", "content": "Do you ship to India?"}, {"role": "assistant", "content": "Yes."},
            {"role": "user", "content": "How long?"}]
    fake = FakeAnthropic()
    tm.wrapAnthropic(fake).messages.create(model="claude-haiku-5-5", max_tokens=50, messages=msgs,
                                           system=[{"type": "text", "text": "You are the store bot."}])
    meta = tm._buffer[0]["metadata"]
    assert meta["conversation"]["system"] == "You are the store bot."
    assert len(meta["conversation"]["messages"]) == 3 and meta["provider"] == "anthropic"
    assert fake.calls[0]["system"] == [{"type": "text", "text": "You are the store bot."}]   # request untouched


def test_anthropic_wrapper_off_by_default():
    tm = make_tm()
    tm.wrapAnthropic(FakeAnthropic()).messages.create(
        model="claude-haiku-5-5", max_tokens=50, messages=[{"role": "user", "content": "hi"}], system="s")
    assert "conversation" not in tm._buffer[0]["metadata"]
