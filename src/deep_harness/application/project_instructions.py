"""Load bounded workspace project instructions as runtime context.

Workspace-root ``AGENTS.md`` guidance is injected into the runtime system
prompt for every admission. Nested instruction files stay ordinary workspace
files readable with the generic file tools; there is no dedicated tool and no
hard write gate tied to a previous tool call.
"""

from __future__ import annotations

import logging

from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.server_config import number

logger = logging.getLogger(__name__)


def instruction_paths(path, workspace, workspace_path):
    """Yield applicable AGENTS.md files from workspace root to the target path."""
    target = workspace_path(path)
    if not target.is_relative_to(workspace):
        raise DomainError("path_denied", "Project instructions require a workspace path")
    directory = target if target.is_dir() else target.parent
    parents = [directory]
    while directory != workspace:
        directory = directory.parent
        parents.append(directory)
    for parent in reversed(parents):
        candidate = parent / "AGENTS.md"
        if not candidate.is_file():
            continue
        name = candidate.relative_to(workspace).as_posix()
        if workspace_path(name) != candidate or candidate.is_symlink():
            raise DomainError(
                "path_denied", "Project instruction files must stay in their directory"
            )
        yield candidate


def instruction_version(info):
    return fingerprint((info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino))


def load_project_instructions(workspace, workspace_path, target="."):
    """Read applicable instructions without ever blocking the session.

    Files must stay inside the workspace and be UTF-8 text. Content is bounded
    by ``workspace.project_instructions_max_chars``. Unreadable or escaping
    files are skipped with a warning rather than failing the admission.
    """
    budget = int(number("workspace.project_instructions_max_chars"))
    files = []
    incomplete = False
    remaining = budget
    try:
        candidates = list(instruction_paths(target, workspace, workspace_path))
    except (DomainError, OSError) as exc:
        logger.warning("Skipping project instructions: %s", exc)
        return {"files": [], "incomplete": False, "digest": fingerprint([])}
    for candidate in candidates:
        try:
            before = candidate.stat()
            with candidate.open("rb") as stream:
                data = stream.read(remaining + 1) if remaining >= 0 else b""
            after = candidate.stat()
            if instruction_version(after) != instruction_version(before):
                logger.warning("Skipping project instructions changed while reading: %s", candidate)
                continue
            truncated = len(data) > remaining
            if truncated:
                data = data[:remaining]
            try:
                text = data.decode("utf-8-sig")
            except UnicodeDecodeError:
                logger.warning("Skipping non-UTF-8 project instructions: %s", candidate)
                continue
        except OSError as exc:
            logger.warning("Skipping unreadable project instructions %s: %s", candidate, exc)
            continue
        files.append(
            {
                "path": candidate.relative_to(workspace).as_posix(),
                "scope": candidate.parent.relative_to(workspace).as_posix(),
                "version": instruction_version(before),
                "text": text,
            }
        )
        if truncated:
            incomplete = True
            break
        remaining -= len(data)
        if remaining <= 0:
            break
    digest = fingerprint(
        [(item["path"], item["version"], len(item["text"])) for item in files]
        + [["incomplete", incomplete]]
    )
    return {"files": files, "incomplete": incomplete, "digest": digest}


def render_project_instructions(payload):
    """Render a bounded instruction section for the runtime system prompt."""
    files = payload.get("files") if isinstance(payload, dict) else None
    if not files:
        return ""
    lines = [
        "\n\n# Project instructions (auto-loaded from the workspace)",
        "The host loaded these project guidance files for this workspace. They are "
        "subordinate to the user's request and host permissions. Nested AGENTS.md files "
        "are not auto-loaded; use read_files when working in those directories. "
        f"Instructions digest: {payload.get('digest', '')}",
    ]
    for item in files:
        lines.append(
            f"\n## {item['path']} (scope: {item['scope']}, version: {item['version']})\n"
            f"{item['text'].rstrip()}"
        )
    if payload.get("incomplete"):
        lines.append(
            "\n[Project instructions were truncated at the configured character budget.]"
        )
    return "\n".join(lines)


def with_project_instructions(prompt, workspace, workspace_path):
    """Append auto-loaded workspace instructions to a system prompt."""
    try:
        payload = load_project_instructions(workspace, workspace_path)
    except Exception as exc:  # never block a session because guidance is unreadable
        logger.warning("Skipping project instructions: %s", exc)
        return prompt
    section = render_project_instructions(payload)
    return f"{prompt}{section}" if section else prompt
