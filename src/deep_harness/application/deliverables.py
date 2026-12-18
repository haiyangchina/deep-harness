"""Register model-authored text deliverables from write tools."""

import asyncio
import hashlib
import json
import logging
import re
from pathlib import Path

from deep_harness.domain.models import DomainError

logger = logging.getLogger(__name__)

MIME_BY_SUFFIX = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".html": "text/html",
    ".htm": "text/html",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".json": "application/json",
    ".csv": "text/csv",
}

SHA256 = re.compile(r"^[a-f0-9]{64}$")


def deliverable_mime(path: str | Path) -> str | None:
    return MIME_BY_SUFFIX.get(Path(path).suffix.lower())


class MarkdownDeliveries:
    """Copies successful write/edit/write_output text outputs into artifact storage.

    Generated deliverables are written once through ``write_output`` (or the
    explicit ``write``/``edit``/``apply_patch`` tools for requested paths). The host
    records the resulting bytes as a session deliverable so the workbench can
    preview, version and locate the file later without asking the model to emit
    the content twice.
    """

    def __init__(self, artifacts):
        self.artifacts = artifacts

    async def capture(
        self,
        *,
        session_id,
        run_id,
        tool_call_id,
        tool_name,
        result,
        workspace,
        root_kind,
        resolve,
    ):
        if self.artifacts is None or not isinstance(result, str):
            return
        try:
            payload = json.loads(result)
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict):
            return
        if tool_name in {"write", "edit", "write_output"}:
            entries = [(payload.get("path"), payload.get("sha256"))]
        elif tool_name == "apply_patch":
            files = payload.get("files")
            if not isinstance(files, list):
                return
            entries = [
                (item.get("path"), item.get("sha256"))
                for item in files
                if isinstance(item, dict)
            ]
        else:
            return
        for relative, expected in entries:
            try:
                await self._capture_one(
                    session_id=session_id,
                    run_id=run_id,
                    tool_call_id=tool_call_id,
                    relative=relative,
                    expected=expected,
                    workspace=Path(workspace),
                    root_kind=root_kind,
                    resolve=resolve,
                )
            except (DomainError, OSError, ValueError) as exc:
                logger.warning(
                    "Deliverable was not registered for %s %s: %s",
                    tool_name,
                    relative,
                    getattr(exc, "code", type(exc).__name__),
                )
            except Exception as exc:  # health: BLE001 -- log only, never alter tool result
                logger.warning(
                    "Deliverable capture failed for %s %s: %s",
                    tool_name,
                    relative,
                    type(exc).__name__,
                )

    async def _capture_one(
        self,
        *,
        session_id,
        run_id,
        tool_call_id,
        relative,
        expected,
        workspace,
        root_kind,
        resolve,
    ):
        if not isinstance(relative, str) or not relative.strip():
            return
        if not isinstance(expected, str) or not SHA256.fullmatch(expected):
            return
        mime = deliverable_mime(relative)
        if mime is None:
            return
        target = resolve(relative)
        workspace = workspace.resolve()
        if not target.is_relative_to(workspace) or not target.is_file():
            return
        limit = self.artifacts.max_upload_bytes
        size = target.stat().st_size
        if size > limit:
            return
        data = await asyncio.to_thread(_read_target, target, limit)
        if hashlib.sha256(data).hexdigest() != expected:
            return
        await self.artifacts.publish_deliverable(
            session_id,
            run_id=run_id,
            tool_call_id=tool_call_id,
            name=target.name,
            kind=mime,
            workspace_path=target.relative_to(workspace).as_posix(),
            source_path=str(target),
            root_kind=root_kind,
            content=data,
        )


def _read_target(target: Path, limit: int) -> bytes:
    with target.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise DomainError("file_too_large", "Deliverable exceeds the artifact size limit")
    if b"\x00" in data:
        raise DomainError("binary_file", "Deliverable must be UTF-8 text")
    data.decode("utf-8")
    return data
