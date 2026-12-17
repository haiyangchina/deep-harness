"""Tests for static/dynamic prompt layering and cache stability."""

from deep_harness.domain.prompt_layers import (
    PromptLayers,
    append_dynamic,
    assemble_prefix,
)


def test_prefix_is_byte_stable_regardless_of_dict_order():
    first = assemble_prefix("Base", tool_schema={"b": 2, "a": 1})
    second = assemble_prefix("Base", tool_schema={"a": 1, "b": 2})
    assert first == second
    assert PromptLayers(first, "").prefix_fingerprint == PromptLayers(second, "").prefix_fingerprint


def test_dynamic_tail_does_not_change_prefix_fingerprint():
    prefix = assemble_prefix("Base", tool_schema=[{"name": "read"}])
    one = append_dynamic(prefix, ["result A"])
    two = append_dynamic(prefix, ["result B", "result C"])
    assert one.prefix_fingerprint == two.prefix_fingerprint
    assert one.full_fingerprint != two.full_fingerprint


def test_render_appends_tail_after_prefix():
    layers = append_dynamic("STATIC", ["dyn"])
    assert layers.render().startswith("STATIC")
    assert layers.render().endswith("dyn")


def test_empty_blocks_are_dropped():
    layers = append_dynamic("S", ["", "  ", "kept"])
    assert layers.dynamic_tail == "kept"


def test_repo_map_section_order_is_fixed():
    a = assemble_prefix("B", tool_schema={"t": 1}, repo_map_prefix="MAP", skill_tier1="SKILL")
    b = assemble_prefix("B", tool_schema={"t": 1}, skill_tier1="SKILL", repo_map_prefix="MAP")
    assert a == b
