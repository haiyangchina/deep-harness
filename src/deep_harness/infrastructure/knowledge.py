"""Profile-local versioned skills and memories, frozen when a session is created."""

import re
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import insert, select, update

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.domain.skills import parse_skill_document
from deep_harness.infrastructure import schema as s
from deep_harness.server_config import number

SKILL_NAME = re.compile(r"^[a-z][a-z0-9-]*$")


def parse_standard_skill(document: str):
    """Parse an agentskills.io-style SKILL.md (legacy two-field form accepted)."""
    return parse_skill_document(
        document,
        name_max=number("skills.name_max_length"),
        description_max=number("skills.max_description_chars"),
        document_max=number("skills.document_max_length"),
        name_pattern=SKILL_NAME,
    )


def parse_skill(document: str):
    """Backward-compatible entry point returning the persisted core fields.

    Tier-3 references and standard metadata are parsed and validated but kept
    inside the stored body so no schema migration is required.
    """
    skill = parse_standard_skill(document)
    return skill.name, skill.description, skill.body


MEMORY_PAGE_SIZE = number("pagination.page_size")


MEMORY_SEARCH_RESULTS = number("pagination.search_results")


class KnowledgeStore:
    def __init__(self, store):
        self.store = store

    async def add_skill(self, document: str):
        name, description, body = parse_skill(document)
        digest = fingerprint({"name": name, "description": description, "body": body})
        async with self.store.transaction() as conn:
            previous = (
                (
                    await conn.execute(
                        select(s.skills)
                        .where(
                            s.skills.c.profile_id == self.store.profile_id,
                            s.skills.c.name == name,
                        )
                        .order_by(s.skills.c.version.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            if previous and previous["active"] and previous["content_hash"] == digest:
                return dict(previous)
            if previous:
                await conn.execute(
                    update(s.skills)
                    .where(
                        s.skills.c.profile_id == self.store.profile_id,
                        s.skills.c.name == name,
                    )
                    .values(active=0)
                )
            row = {
                "id": str(uuid4()),
                "profile_id": self.store.profile_id,
                "name": name,
                "description": description,
                "body": body,
                "version": previous["version"] + 1 if previous else 1,
                "active": 1,
                "content_hash": digest,
            }
            await conn.execute(insert(s.skills).values(**row))
            return row

    async def disable_skill(self, name: str):
        async with self.store.transaction() as conn:
            result = await conn.execute(
                update(s.skills)
                .where(
                    s.skills.c.profile_id == self.store.profile_id,
                    s.skills.c.name == name,
                    s.skills.c.active == 1,
                )
                .values(active=0)
            )
            if result.rowcount != 1:
                raise DomainError("skill_not_found", "Active skill is not available")

    async def list_skills(self):
        async with self.store.engine.connect() as conn:
            rows = await conn.execute(
                select(s.skills)
                .where(s.skills.c.profile_id == self.store.profile_id, s.skills.c.active == 1)
                .order_by(s.skills.c.name)
            )
            return [dict(row) for row in rows.mappings()]

    async def remember(self, content: str, source: str, *, memory_id=None):
        content = content.strip()
        if not 1 <= len(content) <= number("memory.content_max_length") or not 1 <= len(
            source
        ) <= number("memory.max_source_chars"):
            raise DomainError("invalid_memory", "Memory content or source is invalid")
        memory_id = memory_id or str(uuid4())
        digest = fingerprint({"content": content, "source": source})
        async with self.store.transaction() as conn:
            existing = (
                (await conn.execute(select(s.memories).where(s.memories.c.id == memory_id)))
                .mappings()
                .first()
            )
            if existing:
                if (
                    existing["profile_id"] != self.store.profile_id
                    or existing["content_hash"] != digest
                ):
                    raise DomainError("memory_conflict", "Memory identity has different content")
                return dict(existing)
            row = {
                "id": memory_id,
                "profile_id": self.store.profile_id,
                "content": content,
                "source": source,
                "created_at": datetime.now(UTC).isoformat(),
                "active": 1,
                "content_hash": digest,
            }
            await conn.execute(insert(s.memories).values(**row))
            return row

    async def forget(self, memory_id: str):
        async with self.store.transaction() as conn:
            result = await conn.execute(
                update(s.memories)
                .where(
                    s.memories.c.id == memory_id,
                    s.memories.c.profile_id == self.store.profile_id,
                    s.memories.c.active == 1,
                )
                .values(active=0)
            )
            if result.rowcount != 1:
                raise DomainError("memory_not_found", "Active memory is not available")

    async def list_memories(self, limit=MEMORY_PAGE_SIZE):
        if not 1 <= limit <= number("pagination.max_page_size"):
            raise DomainError("invalid_limit", "Memory page size must be 1-100")
        async with self.store.engine.connect() as conn:
            rows = await conn.execute(
                select(s.memories)
                .where(s.memories.c.profile_id == self.store.profile_id, s.memories.c.active == 1)
                .order_by(s.memories.c.created_at.desc(), s.memories.c.id.desc())
                .limit(limit)
            )
            return [dict(row) for row in rows.mappings()]

    async def snapshot(self):
        skills = await self.list_skills()
        memories = (await self.list_memories(limit=number("memory.max_snapshot_items")))[::-1]
        if len(skills) > number("skills.max_snapshot_items") or sum(
            len(row["body"]) for row in skills
        ) > number("skills.max_snapshot_chars"):
            raise DomainError("skill_budget", "Active skills exceed the session prompt budget")
        if sum(len(row["content"]) for row in memories) > number("memory.max_snapshot_chars"):
            raise DomainError("memory_budget", "Recent memories exceed the session prompt budget")
        return {
            "skills": [
                {
                    key: row[key]
                    for key in ("name", "description", "body", "version", "content_hash")
                }
                for row in skills
            ],
            "memories": [
                {key: row[key] for key in ("id", "content", "source", "content_hash")}
                for row in memories
            ],
        }

    async def search(self, query: str, limit=MEMORY_SEARCH_RESULTS):
        if (
            not query.strip()
            or len(query) > number("pagination.search_query_chars")
            or not 1 <= limit <= number("pagination.max_search_results")
        ):
            raise DomainError(
                "invalid_search", "Memory search needs 1-200 characters and 1-50 results"
            )
        phrase = '"' + query.strip().replace('"', '""') + '"'
        escaped = query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        async with self.store.engine.connect() as conn:
            rows = await conn.exec_driver_sql(
                "SELECT m.id, m.content, m.source FROM memories_fts "
                "JOIN memories AS m ON m.rowid = memories_fts.rowid "
                "WHERE memories_fts MATCH ? AND memories_fts.profile_id = ? AND m.active = 1 "
                "UNION SELECT m.id, m.content, m.source FROM memories AS m "
                "WHERE m.profile_id = ? AND m.active = 1 AND m.content LIKE ? ESCAPE '\\' "
                "LIMIT ?",
                (phrase, self.store.profile_id, self.store.profile_id, f"%{escaped}%", limit),
            )
            return [dict(row._mapping) for row in rows]


def render_prompt(base: str, snapshot: dict):
    pieces = [base]
    for skill in snapshot["skills"]:
        pieces.append(f"Skill {skill['name']} ({skill['description']}):\n{skill['body']}")
    if snapshot["memories"]:
        pieces.append(
            "Profile memories frozen for this conversation:\n"
            + "\n".join(f"- {row['content']}" for row in snapshot["memories"])
        )
    return "\n\n".join(pieces)


def skill_tier1(snapshot: dict) -> str:
    """Always-present skill metadata lines (name + description only)."""
    lines = [
        f"- {row['name']}: {row['description']}"
        for row in sorted(snapshot.get("skills", []), key=lambda item: item["name"])
    ]
    if not lines:
        return ""
    return "Available skills (ask to activate one to load its instructions):\n" + "\n".join(lines)


def render_skill_tier2(snapshot: dict, name: str) -> str | None:
    """Load a skill's core instructions on activation (tier-2)."""
    for row in snapshot.get("skills", []):
        if row["name"] == name:
            try:
                document = parse_standard_skill(row["body"])
            except Exception:
                return row["body"]
            return document.tier2()
    return None


def render_prompt_layered(base: str, snapshot: dict) -> str:
    """Dynamic layered rendering: tier-1 metadata always, full bodies deferred.

    Unlike ``render_prompt`` this keeps only skill metadata in the static
    prefix, reducing prompt-cache churn and token cost. Tier-2/tier-3 content
    is retrieved on activation via ``render_skill_tier2`` and reference lookups.
    """
    pieces = [base]
    tier1 = skill_tier1(snapshot)
    if tier1:
        pieces.append(tier1)
    if snapshot.get("memories"):
        pieces.append(
            "Profile memories frozen for this conversation:\n"
            + "\n".join(f"- {row['content']}" for row in snapshot["memories"])
        )
    return "\n\n".join(pieces)
