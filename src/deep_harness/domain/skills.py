"""Standard Agent Skills document parsing, independent of any framework.

Compatible with the agentskills.io ``SKILL.md`` frontmatter contract while
accepting the project's legacy two-field form. Progressive disclosure is
expressed as sections: tier-1 metadata (name + description) is always in the
prompt, tier-2 body is loaded when the skill is active, and tier-3 ``references``
are kept as named segments for on-demand retrieval.

The parser never executes bundled content; it only returns inert strings.
"""

from dataclasses import dataclass, field

from deep_harness.domain.models import DomainError

# agentskills.io required + recommended fields (frontmatter only).
STANDARD_FIELDS = {
    "name",
    "description",
    "license",
    "compatibility",
    "metadata",
    "allowed-tools",
}
LEGACY_FIELDS = {"name", "description"}
ALLOWED_TOOLS_SEPARATORS = (",", " ")

REFERENCE_MARKER = "### "


@dataclass(frozen=True)
class SkillDocument:
    name: str
    description: str
    body: str  # full instructions after frontmatter, references included
    allowed_tools: tuple[str, ...] = ()
    license: str | None = None
    compatibility: str | None = None
    references: dict[str, str] = field(default_factory=dict)
    core: str = ""  # tier-2 instructions before the first reference segment

    def tier1(self) -> str:
        """Always-present metadata line."""
        return f"Skill {self.name} ({self.description})"

    def tier2(self) -> str:
        """Instructions loaded when the skill is active (without references)."""
        return self.core

    def reference(self, name: str) -> str | None:
        """Return a tier-3 reference segment by name."""
        return self.references.get(name)


def _split_references(body: str) -> tuple[str, dict[str, str]]:
    """Split ``### ReferenceName`` segments out of the skill body.

    A reference is a named section whose heading is ``### <name>``. Everything
    before the first such heading is tier-2 instructions. Unknown heading levels
    remain part of the body. Names are trimmed and must be non-empty.
    """
    lines = body.replace("\r\n", "\n").split("\n")
    core: list[str] = []
    references: dict[str, str] = {}
    current: str | None = None
    buffer: list[str] = []
    for line in lines:
        if line.startswith(REFERENCE_MARKER):
            if current is not None:
                references[current] = "\n".join(buffer).strip()
            current = line[len(REFERENCE_MARKER):].strip()
            if not current:
                raise DomainError("skill_format", "Reference segment needs a name")
            buffer = []
        elif current is None:
            core.append(line)
        else:
            buffer.append(line)
    if current is not None:
        references[current] = "\n".join(buffer).strip()
    return "\n".join(core).strip(), references


def _parse_allowed_tools(value: str) -> tuple[str, ...]:
    parts = [part.strip() for part in value.replace(";", ",").split(",") if part.strip()]
    if not parts and value.strip():
        parts = value.split()
    seen = set()
    result = []
    for part in parts:
        if not all(c.isalnum() or c in "-_" for c in part):
            raise DomainError("skill_format", "Invalid tool name in allowed-tools")
        if part not in seen:
            seen.add(part)
            result.append(part)
    return tuple(result)


def parse_skill_document(
    document: str,
    *,
    name_max: int,
    description_max: int,
    document_max: int,
    name_pattern,
) -> SkillDocument:
    """Parse and validate a SKILL.md document.

    ``name_pattern`` is a compiled regex supplied by the caller so this module
    stays independent of storage configuration.
    """
    if not document or len(document) > document_max:
        raise DomainError("skill_too_large", "Skill exceeds the configured size limit")
    lines = document.replace("\r\n", "\n").split("\n")
    if len(lines) < 3 or lines[0].strip() != "---":
        raise DomainError("skill_format", "Skill needs frontmatter with name and description")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise DomainError("skill_format", "Skill frontmatter is not closed") from exc

    metadata: dict[str, str] = {}
    for line in lines[1:end]:
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or not key:
            raise DomainError("skill_format", "Malformed frontmatter line")
        if key not in STANDARD_FIELDS and not key.startswith("x-"):
            raise DomainError("skill_format", f"Unsupported frontmatter field: {key}")
        if key in metadata:
            raise DomainError("skill_format", f"Duplicate frontmatter field: {key}")
        metadata[key] = value.strip()

    name = metadata.get("name", "")
    description = metadata.get("description", "")
    if (
        len(name) > name_max
        or not name_pattern.fullmatch(name)
        or not 1 <= len(description) <= description_max
    ):
        raise DomainError("skill_format", "Skill name or description is invalid")

    raw_body = "\n".join(lines[end + 1:]).strip()
    if not raw_body:
        raise DomainError("skill_format", "Skill body must not be empty")
    core, references = _split_references(raw_body)
    if not core:
        raise DomainError("skill_format", "Skill needs tier-2 instructions")
    if len(references) > number_of_reference_limit():
        raise DomainError("skill_format", "Too many reference segments")

    return SkillDocument(
        name=name,
        description=description,
        body=raw_body,
        allowed_tools=_parse_allowed_tools(metadata.get("allowed-tools", "")),
        license=metadata.get("license") or None,
        compatibility=metadata.get("compatibility") or None,
        references=references,
        core=core,
    )


def number_of_reference_limit() -> int:
    """Bound reference segments to keep the parser deterministic."""
    return 32


def validate_tool_binding(document: SkillDocument, granted_tools) -> None:
    """Reject skills that request tools the session has not been granted.

    ``allowed-tools`` is advisory in the open format; here it is a real boundary.
    An empty declaration means the skill needs no tools.
    """
    granted = set(granted_tools)
    missing = set(document.allowed_tools) - granted
    if missing:
        raise DomainError(
            "skill_tool_binding",
            "Skill requires tools not granted to this session: " + ", ".join(sorted(missing)),
        )
