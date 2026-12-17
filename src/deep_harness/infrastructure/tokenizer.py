"""Exact token counting with a deterministic, dependency-free fallback.

`tiktoken` is an optional accelerator: when it is absent, or the requested
encoding is unknown, counting falls back to a byte-based estimate that is
always marked as such. Callers must never present the fallback as provider
billing or as an exact tokenizer count. Counting is pure and side-effect free
so it can be used both in the budget guard and in context projection.
"""

from __future__ import annotations

from functools import lru_cache

# Conservative fallback: bytes per token. UTF-8 text for code and CJK mostly
# lands between 2.5 and 4 bytes/token; 3.5 is a neutral midpoint. The estimate
# is deliberately rounded up by one token so a guard never under-counts.
_FALLBACK_BYTES_PER_TOKEN = 3.5

# Models whose tokenization is close enough to a known tiktoken encoding.
# Unknown models (notably local Ollama models) stay on the explicit estimate.
_ENCODING_HINTS = (
    ("gpt-5", "o200k_base"),
    ("gpt-4o", "o200k_base"),
    ("o1", "o200k_base"),
    ("o3", "o200k_base"),
    ("gpt-4", "cl100k_base"),
    ("gpt-3.5", "cl100k_base"),
    ("text-embedding-3", "cl100k_base"),
)


@lru_cache(maxsize=16)
def _encoding(name: str):
    """Return a cached tiktoken encoding or None when unavailable."""
    try:
        import tiktoken
    except ImportError:
        return None
    try:
        return tiktoken.get_encoding(name)
    except (ValueError, KeyError):
        return None


def encoding_for_model(model: str | None) -> str | None:
    """Resolve a model name to a known encoding, or None for unknown models."""
    if not model:
        return None
    lowered = model.lower()
    for hint, encoding in _ENCODING_HINTS:
        if lowered.startswith(hint) or lowered == hint:
            return encoding
    return None


def count_tokens(text: str, *, model: str | None = None, encoding: str | None = None) -> dict:
    """Count tokens in ``text``.

    Returns ``{"tokens": int, "exact": bool, "encoding": str | None}``.
    ``exact`` is only true when a real tiktoken encoding performed the count.
    """
    name = encoding or encoding_for_model(model)
    if name is not None:
        codec = _encoding(name)
        if codec is not None:
            return {"tokens": len(codec.encode(text)), "exact": True, "encoding": name}
    size = len(text.encode("utf-8"))
    return {
        "tokens": int(size / _FALLBACK_BYTES_PER_TOKEN) + 1,
        "exact": False,
        "encoding": None,
    }


def count_messages(messages, *, model: str | None = None, encoding: str | None = None) -> dict:
    """Count tokens across a project-shaped message list.

    Messages may be dicts (project wire format) or objects with ``content``.
    A small per-message overhead mirrors chat framing without pretending to be
    any particular provider's exact template.
    """
    import json

    name = encoding or encoding_for_model(model)
    codec = _encoding(name) if name is not None else None
    total = 0
    exact = codec is not None
    for message in messages:
        if isinstance(message, dict):
            content = message.get("content", "")
        else:
            content = getattr(message, "content", "")
        if not isinstance(content, str):
            content = json.dumps(content, ensure_ascii=False, default=str)
        if codec is not None:
            total += len(codec.encode(content)) + 4
        else:
            total += int(len(content.encode("utf-8")) / _FALLBACK_BYTES_PER_TOKEN) + 5
    return {"tokens": total, "exact": exact, "encoding": name if exact else None}
