"""Standard agentskills.io documents remain inert and bounded."""

import re

import pytest

from deep_harness.bootstrap import ProjectHost
from deep_harness.domain.models import DomainError
from deep_harness.domain.skills import parse_skill_document, validate_tool_binding

NAME = re.compile(r"^[a-z][a-z0-9-]*$")


def parse(document):
    return parse_skill_document(
        document,
        name_max=64,
        description_max=240,
        document_max=20000,
        name_pattern=NAME,
    )


def test_standard_frontmatter_is_parsed():
    doc = parse(
        "---\nname: code-review\ndescription: Review code\n"
        "license: Apache-2.0\ncompatibility: Needs read tools\n"
        "allowed-tools: read, search_files\n---\n"
        "Review the diff carefully.\n"
    )
    assert doc.name == "code-review"
    assert doc.license == "Apache-2.0"
    assert doc.allowed_tools == ("read", "search_files")
    assert doc.tier1() == "Skill code-review (Review code)"
    assert "Review the diff" in doc.tier2()


def test_progressive_disclosure_segments():
    doc = parse(
        "---\nname: pdf\ndescription: Extract PDFs\n---\n"
        "Use pdfplumber.\n"
        "### api-errors\n"
        "See the error table.\n"
    )
    assert "pdfplumber" in doc.tier2()
    assert "error table" not in doc.tier2()
    assert doc.reference("api-errors") == "See the error table."
    assert doc.reference("missing") is None


def test_legacy_two_field_form_still_parses():
    doc = parse("---\nname: concise\ndescription: Answer briefly\n---\nBe brief.\n")
    assert doc.name == "concise"
    assert doc.body.strip() == "Be brief."


def test_unknown_frontmatter_rejected():
    with pytest.raises(DomainError):
        parse("---\nname: x\ndescription: y\nevil: z\n---\nbody\n")


def test_tool_binding_rejects_ungranted_tools():
    doc = parse(
        "---\nname: writer\ndescription: Writes\nallowed-tools: write\n---\nbody\n"
    )
    validate_tool_binding(doc, {"read", "write", "terminal"})  # all required tools granted
    with pytest.raises(DomainError):
        validate_tool_binding(doc, {"read"})  # write is required but not granted


async def test_install_skill_rejects_unknown_tool(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path)
    try:
        app = await host.application("one")
        document = (
            "---\nname: bad\ndescription: Bad skill\n"
            "allowed-tools: nonexistent_tool\n---\nDo a thing.\n"
        )
        with pytest.raises(DomainError):
            await app.install_skill(document)
    finally:
        await host.close()


async def test_standard_skill_installs_and_is_frozen(tmp_path):
    host = ProjectHost(tmp_path / "state", tmp_path)
    try:
        app = await host.application("one")
        document = (
            "---\nname: reviewer\ndescription: Reviews\n"
            "allowed-tools: read\n---\nRead carefully.\n"
        )
        row = await app.install_skill(document)
        assert row["name"] == "reviewer"
        skills = await app.knowledge.list_skills()
        assert skills[0]["name"] == "reviewer"
    finally:
        await host.close()
