"""Host-managed generated outputs: project output directory and timestamped names."""

import hashlib
import os
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from deep_harness.application.atomic_files import MAX_FILE_BYTES, atomic_write
from deep_harness.domain.models import DomainError
from deep_harness.server_config import number, setting

_TIMESTAMP_PREFIX = re.compile(r"^\d{8}-\d{6}-")
_TIMESTAMP_SUFFIX = re.compile(r"-\d{8}-\d{6}$")


class OutputArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str = Field(min_length=1, max_length=200)
    content: str = Field(max_length=MAX_FILE_BYTES)


def _allowed_extensions():
    return {
        (value if str(value).startswith(".") else f".{value}").lower()
        for value in setting("outputs.allowed_extensions")
    }


def output_directory(workspace, resolve):
    """Resolve the configured workspace-relative output directory safely."""
    configured = str(setting("outputs.directory")).strip()
    relative = Path(configured)
    if not configured or relative.is_absolute() or ".." in relative.parts:
        raise DomainError("output_config", "Output directory must be workspace-relative")
    root = resolve(configured)
    workspace = Path(workspace).resolve()
    if not root.is_relative_to(workspace) or root == workspace:
        raise DomainError("path_denied", "Output directory must stay inside the workspace")
    if root.exists() and not root.is_dir():
        raise DomainError("output_config", "Output directory is not a directory")
    return root, relative.as_posix()


def split_name(name):
    """Return (stem, extension) for a model-supplied semantic output name."""
    leaf = name.replace("\\", "/").rsplit("/", 1)[-1].strip()
    allowed = _allowed_extensions()
    suffix = Path(leaf).suffix.lower()
    if suffix in allowed:
        ext = suffix
        stem = leaf[: -len(suffix)]
    else:
        ext = str(setting("outputs.default_extension")).lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        stem = leaf
    stem = _TIMESTAMP_PREFIX.sub("", stem)
    stem = _TIMESTAMP_SUFFIX.sub("", stem)
    return stem, ext


def slugify(text, *, max_chars=None):
    limit = int(number("outputs.max_slug_chars") if max_chars is None else max_chars)
    normalized = unicodedata.normalize("NFKC", text).strip().lower()
    chars = []
    for char in normalized:
        chars.append(char if (char.isalnum() or char in "-_") else "-")
    slug = re.sub(r"-{2,}", "-", "".join(chars)).strip("-_")
    if len(slug) > limit:
        slug = slug[:limit].rstrip("-_")
    return slug or str(setting("outputs.fallback_slug"))


def output_timestamp(now=None):
    if now is not None:
        moment = now
    else:
        zone_name = str(setting("outputs.timezone")).strip()
        if zone_name.lower() in {"", "local", "system"}:
            moment = datetime.now().astimezone()
        else:
            try:
                zone = ZoneInfo(zone_name)
            except Exception as exc:
                raise DomainError(
                    "output_config", f"Unknown output timezone {zone_name!r}"
                ) from exc
            moment = datetime.now(zone)
    return moment.strftime(str(setting("outputs.timestamp_format")))


def reserve_output(root: Path, stem: str, extension: str, stamp: str) -> Path:
    """Create an exclusive placeholder so concurrent calls never share a filename."""
    root.mkdir(parents=True, exist_ok=True)
    base = f"{stem}-{stamp}"
    limit = int(number("outputs.collision_limit"))
    for index in range(1, max(1, limit) + 1):
        suffix = "" if index == 1 else f"-{index}"
        candidate = root / f"{base}{suffix}{extension}"
        try:
            descriptor = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
        except FileExistsError:
            continue
        os.close(descriptor)
        return candidate
    raise DomainError(
        "output_collision", "Too many outputs share the same name and timestamp"
    )


def write_output(arguments: OutputArgs, workspace, resolve, *, now=None):
    """Write a generated file under the project output directory with a timestamped name."""
    root, configured_dir = output_directory(workspace, resolve)
    stem, extension = split_name(arguments.name)
    slug = slugify(stem)
    target = reserve_output(root, slug, extension, output_timestamp(now))
    data = arguments.content.encode("utf-8")
    try:
        atomic_write(target, data)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    relative = target.relative_to(Path(workspace).resolve()).as_posix()
    return {
        "path": relative,
        "bytes_written": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "output_dir": configured_dir,
    }
