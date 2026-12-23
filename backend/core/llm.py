import os
import logging
import time
import hashlib
from abc import ABC, abstractmethod
from typing import Optional, Any

logger = logging.getLogger(__name__)

MODEL_MAP: dict[str, dict[str, str]] = {
    "groq": {
        "fast":  os.getenv("GROQ_FAST_MODEL",  "openai/gpt-oss-20b"),
        "smart": os.getenv("GROQ_SMART_MODEL", "openai/gpt-oss-120b"),
    },
    "openai": {
        "fast":  os.getenv("OPENAI_FAST_MODEL",  "gpt-4o-mini"),
        "smart": os.getenv("OPENAI_SMART_MODEL", "gpt-4o"),
    },
    "anthropic": {
        "fast":  os.getenv("ANTHROPIC_FAST_MODEL",  "claude-haiku-5-5"),
        "smart": os.getenv("ANTHROPIC_SMART_MODEL", "claude-sonnet-5-5"),
    },
}


class LLMUnavailableError(RuntimeError):
    """No judge model could answer (no key, bad key, network down, or every provider
    is temporarily disabled). The API turns this into a 503 with a clear message."""


class _Provider(ABC):
    name: str

    @abstractmethod
    def complete(self, messages: list[dict], system: str,
                 model: str, max_tokens: int, json_mode: bool) -> str: ...

    @abstractmethod
    def is_available(self) -> bool: ...


class _GroqKeyState:
    def __init__(self, key: str):
        self.key = key
        self.breaker = _CircuitBreaker(max_failures=3, reset_timeout=60.0)
        self._rate_limited_until: float = 0.0

    @property
    def is_rate_limited(self) -> bool:
        return time.time() < self._rate_limited_until

    def mark_rate_limited(self, retry_after: float = 15.0) -> None:
        self._rate_limited_until = time.time() + retry_after

    @property
    def is_usable(self) -> bool:
        return not self.breaker.is_open and not self.is_rate_limited


class _GroqProvider(_Provider):
    name = "groq"

    def __init__(self) -> None:
        raw_keys = os.getenv("GROQ_API_KEYS", os.getenv("GROQ_API_KEY", ""))
        keys = [k.strip() for k in raw_keys.split(",") if k.strip()]
        self._key_states: list[_GroqKeyState] = [_GroqKeyState(k) for k in keys]
        self._clients: dict[str, Any] = {}
        self._next_idx = 0

    def is_available(self) -> bool:
        return len(self._key_states) > 0

    def _get_client(self, key: str):
        if key not in self._clients:
            import groq
            self._clients[key] = groq.Groq(api_key=key)
        return self._clients[key]

    def _select_key_state(self) -> Optional["_GroqKeyState"]:
        if not self._key_states:
            return None
        n = len(self._key_states)
        for offset in range(n):
            idx = (self._next_idx + offset) % n
            state = self._key_states[idx]
            if state.is_usable:
                self._next_idx = (idx + 1) % n
                return state
        return None

    def complete(self, messages, system, model, max_tokens, json_mode) -> str:
        state = self._select_key_state()
        if state is None:
            raise RuntimeError("All Groq API keys are rate-limited or unhealthy")

        client = self._get_client(state.key)
        model_name = MODEL_MAP["groq"].get(model, model)
        all_msgs = ([{"role": "system", "content": system}] + messages) if system else messages
        # gpt-oss is a reasoning model: hidden reasoning tokens count against
        # max_tokens, so a small cap (e.g. 5 for "reply with a number") would
        # return an empty answer. Give it headroom.
        if "gpt-oss" in model_name:
            max_tokens += 1024
        kwargs: dict = {"model": model_name, "messages": all_msgs, "max_tokens": max_tokens}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}

        try:
            resp = client.chat.completions.create(**kwargs)
            state.breaker.record_success()
            return resp.choices[0].message.content or ""
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status == 429:
                retry_after = 15.0
                headers = getattr(getattr(exc, "response", None), "headers", {}) or {}
                if "retry-after" in headers:
                    try:
                        retry_after = float(headers["retry-after"])
                    except ValueError:
                        pass
                state.mark_rate_limited(retry_after)
                logger.info("Groq key ...%s rate-limited, cooling down %.0fs", state.key[-6:], retry_after)
            else:
                state.breaker.record_failure()
                logger.warning("Groq key ...%s failed: %s", state.key[-6:], exc)
            raise


class _OpenAIProvider(_Provider):
    name = "openai"
    def __init__(self) -> None:
        self._client: Any = None
    def is_available(self) -> bool:
        return bool(os.getenv("OPENAI_API_KEY"))
    def _get_client(self):
        if self._client is None:
            import openai
            self._client = openai.OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
        return self._client
    def complete(self, messages, system, model, max_tokens, json_mode) -> str:
        client = self._get_client()
        model_name = MODEL_MAP["openai"].get(model, model)
        all_msgs = ([{"role": "system", "content": system}] + messages) if system else messages
        kwargs: dict = {"model": model_name, "messages": all_msgs, "max_tokens": max_tokens}
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        resp = client.chat.completions.create(**kwargs)
        return resp.choices[0].message.content or ""


class _AnthropicProvider(_Provider):
    name = "anthropic"
    def __init__(self) -> None:
        self._client: Any = None
    def is_available(self) -> bool:
        return bool(os.getenv("ANTHROPIC_API_KEY"))
    def _get_client(self):
        if self._client is None:
            import anthropic
            self._client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        return self._client
    def complete(self, messages, system, model, max_tokens, json_mode) -> str:
        client = self._get_client()
        model_name = MODEL_MAP["anthropic"].get(model, model)
        kwargs: dict = {"model": model_name, "messages": messages, "max_tokens": max_tokens}
        if system:
            kwargs["system"] = system
        resp = client.messages.create(**kwargs)
        content = resp.content[0]
        return content.text if hasattr(content, "text") else ""


class _CircuitBreaker:
    def __init__(self, max_failures: int = 3, reset_timeout: float = 60.0) -> None:
        self.max_failures  = max_failures
        self.reset_timeout = reset_timeout
        self._failures     = 0
        self._opened_at: Optional[float] = None

    @property
    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if time.time() - self._opened_at > self.reset_timeout:
            self._opened_at = None
            self._failures  = 0
            return False
        return True

    def record_success(self) -> None:
        self._failures  = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.max_failures:
            self._opened_at = time.time()
            logger.warning("Circuit breaker opened after %d failures", self._failures)


class _ProviderChain:
    MAX_RETRIES = 5

    def __init__(self) -> None:
        primary = os.getenv("LLM_PROVIDER", "groq").lower()
        all_providers: list[_Provider] = [_GroqProvider(), _OpenAIProvider(), _AnthropicProvider()]
        available = [p for p in all_providers if p.is_available()]
        available.sort(key=lambda p: (0 if p.name == primary else 1))
        if not available:
            raise LLMUnavailableError("No LLM provider configured. Set GROQ_API_KEY, OPENAI_API_KEY, or ANTHROPIC_API_KEY.")
        self._providers = available
        self._breakers  = {p.name: _CircuitBreaker() for p in available}
        logger.info("LLM provider chain: %s", " → ".join(p.name for p in available))

    def has_provider(self, name: str) -> bool:
        return any(p.name == name for p in self._providers)

    def complete(self, messages: list[dict], system: str = "", model: str = "fast",
                max_tokens: int = 500, json_mode: bool = False,
                provider: Optional[str] = None) -> str:
        last_error: Optional[Exception] = None
        providers = self._providers
        if provider is not None:
            # Pinned provider: never fall back to another one, so a replay or
            # comparison really measures the model that was asked for.
            providers = [p for p in self._providers if p.name == provider]
            if not providers:
                raise RuntimeError(f"Provider '{provider}' is not configured (no API key set)")
        for provider in providers:
            breaker = self._breakers[provider.name]
            if breaker.is_open:
                continue
            for attempt in range(self.MAX_RETRIES):
                try:
                    result = provider.complete(messages, system, model, max_tokens, json_mode)
                    breaker.record_success()
                    return result
                except Exception as exc:
                    last_error = exc
                    status = getattr(getattr(exc, "response", None), "status_code", None)
                    if status == 429 and provider.name == "groq":
                        # Key-level rate limit already recorded inside _GroqProvider —
                        # retry immediately, a different key will be selected.
                        continue
                    breaker.record_failure()
                    logger.warning("Provider %s attempt %d failed: %s", provider.name, attempt + 1, exc)
                    if attempt < self.MAX_RETRIES - 1:
                        time.sleep(0.5 * (attempt + 1))
        if last_error is None:
            raise LLMUnavailableError(
                "All LLM providers are temporarily disabled after repeated failures. "
                "Check the API key and network, then retry in about a minute.")
        raise LLMUnavailableError(f"All LLM providers failed. Last error: {last_error}")


_chain: Optional[_ProviderChain] = None

def _get_chain() -> _ProviderChain:
    global _chain
    if _chain is None:
        _chain = _ProviderChain()
    return _chain


def chat(messages: list[dict], system: str = "", model: str = "fast",
         max_tokens: int = 500, json_mode: bool = False,
         provider: Optional[str] = None) -> str:
    return _get_chain().complete(messages=messages, system=system, model=model,
                                  max_tokens=max_tokens, json_mode=json_mode,
                                  provider=provider)


def provider_available(name: str) -> bool:
    """True if `name` (groq / openai / anthropic) has an API key configured."""
    try:
        return _get_chain().has_provider(name)
    except RuntimeError:          # no provider configured at all
        return False



_embed_model = None
_embedding_cache: dict[str, list[float]] = {}
_MAX_CACHE = 500
_HASH_DIMS = 384          # same width as all-MiniLM-L6-v2, so vector stores stay compatible


def embedding_backend() -> str:
    """Which embedder is active.

    "st"   - sentence-transformers (better semantic matching; `pip install -r backend/requirements-ml.txt`)
    "hash" - built-in, dependency-free feature hashing: good at near-duplicate failures,
             weaker on paraphrases. Used automatically when sentence-transformers is absent.
    Force one with EMBED_BACKEND=st|hash.
    """
    forced = os.getenv("EMBED_BACKEND", "").lower()
    if forced in ("st", "hash"):
        return forced
    import importlib.util
    return "st" if importlib.util.find_spec("sentence_transformers") else "hash"


def collection_suffix() -> str:
    """Vector collections made by different embedders must not be mixed."""
    return "" if embedding_backend() == "st" else "_hash"


def _hash_embed(text: str) -> list[float]:
    """Signed feature hashing over word unigrams + bigrams, L2-normalised."""
    import math
    import re
    words = re.findall(r"\w+", text.lower())
    feats = words + [f"{a} {b}" for a, b in zip(words, words[1:])]
    vec = [0.0] * _HASH_DIMS
    counts: dict[str, int] = {}
    for f in feats:
        counts[f] = counts.get(f, 0) + 1
    for f, c in counts.items():
        h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "big")
        sign = 1.0 if (h >> 63) & 1 else -1.0
        vec[h % _HASH_DIMS] += sign * (1.0 + math.log(c))
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _get_embed_model():
    global _embed_model
    if _embed_model is None:
        from sentence_transformers import SentenceTransformer
        logger.info("Loading sentence-transformers model...")
        _embed_model = SentenceTransformer(os.getenv("EMBED_MODEL", "all-MiniLM-L6-v2"))
    return _embed_model


def embed(texts: list[str]) -> list[list[float]]:
    if embedding_backend() == "hash":
        return [_hash_embed(t) for t in texts]
    model = _get_embed_model()
    result: list[Optional[list[float]]] = [None] * len(texts)
    to_compute: list[str] = []
    compute_idx: list[int] = []

    for i, text in enumerate(texts):
        key = hashlib.md5(text.encode()).hexdigest()
        if key in _embedding_cache:
            result[i] = _embedding_cache[key]
        else:
            to_compute.append(text)
            compute_idx.append(i)

    if to_compute:
        computed = model.encode(to_compute, show_progress_bar=False, batch_size=32).tolist()
        for idx, embedding, text in zip(compute_idx, computed, to_compute):
            key = hashlib.md5(text.encode()).hexdigest()
            result[idx] = embedding
            _embedding_cache[key] = embedding
            if len(_embedding_cache) > _MAX_CACHE:
                del _embedding_cache[next(iter(_embedding_cache))]

    return [r for r in result if r is not None]