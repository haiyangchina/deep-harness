"""Static/dynamic prompt layering for provider prefix-cache stability.

Provider prompt caching (OpenAI, Anthropic, Ollama) only rewards an exact,
stable prefix. Anything that mutates the front of the prompt -- tool order, a
changing repo map, model switch -- invalidates every cached token. This module
makes the split explicit: immutable scaffolding goes in the static prefix,
fresh search results are appended to the dynamic tail. It is pure and
framework-free so both engines can share it.
"""

from __future__ import annotations

from dataclasses import dataclass

from deep_harness.domain.identity import fingerprint


@dataclass(frozen=True)
class PromptLayers:
    static_prefix: str
    dynamic_tail: str

    def render(self) -> str:
        if not self.dynamic_tail:
            return self.static_prefix
        return f"{self.static_prefix}\n\n{self.dynamic_tail}"

    @property
    def prefix_fingerprint(self) -> str:
        return fingerprint(self.static_prefix)

    @property
    def full_fingerprint(self) -> str:
        return fingerprint(self.render())


def assemble_prefix(
    base_prompt: str,
    *,
    tool_schema: object,
    repo_map_prefix: str = "",
    skill_tier1: str = "",
) -> str:
    """Build a byte-stable prefix from ordered, immutable components.

    Tool schemas are serialized with sorted keys so dict insertion order can
    never perturb the prefix. Optional sections are appended in a fixed order
    and omitted entirely when empty, avoiding blank-line churn.
    """
    import json

    pieces = [base_prompt.strip()]
    if tool_schema:
        encoded = json.dumps(tool_schema, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        pieces.append("Available tools:\n" + encoded)
    if skill_tier1.strip():
        pieces.append(skill_tier1.strip())
    if repo_map_prefix.strip():
        pieces.append(repo_map_prefix.strip())
    return "\n\n".join(piece for piece in pieces if piece)


def append_dynamic(prefix: str, dynamic_blocks: list[str]) -> PromptLayers:
    """Append fresh, append-only context blocks after a stable prefix."""
    tail = "\n\n".join(block.strip() for block in dynamic_blocks if block and block.strip())
    return PromptLayers(prefix, tail)
