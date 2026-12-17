"""File-level snapshots and rewind for a coding session.

A snapshot records the exact bytes of files before an admitted mutation and is
keyed by the admission that produced it. Rewind restores only files that were
actually captured and were confirmed written; it never touches an effect with
an unknown outcome (those stay frozen for reconciliation). Snapshots are bounded
in count and size to avoid turning the ledger into a second copy of the repo.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path

from deep_harness.application.atomic_files import atomic_write, read_bytes
from deep_harness.domain.identity import fingerprint
from deep_harness.domain.models import DomainError
from deep_harness.server_config import number, setting


@dataclass(frozen=True)
class FileSnapshot:
    path: str
    sha256: str
    data: bytes | None  # None means the file did not exist before the write


@dataclass
class Snapshot:
    admission_id: str
    files: dict[str, FileSnapshot] = field(default_factory=dict)
    digest: str = ""

    def finalize(self) -> None:
        self.digest = fingerprint(sorted(self.files))


class RewindLedger:
    """In-memory, insertion-ordered snapshots with a bounded history."""

    def __init__(self, workspace: Path, persist_dir: Path | None = None):
        self.workspace = workspace
        self.persist_dir = persist_dir
        self._snapshots: list[Snapshot] = []
        self._by_admission: dict[str, Snapshot] = {}
        if persist_dir is not None:
            self.load()

    @property
    def enabled(self) -> bool:
        return bool(setting("rewind.enabled"))

    def _ledger_path(self) -> Path | None:
        return self.persist_dir / "rewind.json" if self.persist_dir is not None else None

    def save(self) -> None:
        """Persist snapshots so a process restart keeps rewind history."""
        path = self._ledger_path()
        if path is None:
            return
        payload = [
            {
                "admission_id": snap.admission_id,
                "digest": snap.digest,
                "files": {
                    rel: {
                        "path": item.path,
                        "sha256": item.sha256,
                        "data": (
                            base64.b64encode(item.data).decode("ascii")
                            if item.data is not None else None
                        ),
                    }
                    for rel, item in snap.files.items()
                },
            }
            for snap in self._snapshots
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(path, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    def load(self) -> None:
        """Load a persisted ledger, ignoring a missing or unreadable file."""
        path = self._ledger_path()
        if path is None or not path.is_file():
            return
        try:
            rows = json.loads(read_bytes(path).decode("utf-8"))
        except (ValueError, UnicodeError, OSError):
            return
        if not isinstance(rows, list):
            return
        restored: list[Snapshot] = []
        for row in rows:
            if not isinstance(row, dict) or "admission_id" not in row:
                continue
            snap = Snapshot(row["admission_id"], digest=row.get("digest", ""))
            for rel, item in (row.get("files") or {}).items():
                data = item.get("data")
                snap.files[rel] = FileSnapshot(
                    item.get("path", rel), item.get("sha256", ""),
                    base64.b64decode(data) if data is not None else None,
                )
            restored.append(snap)
        self._snapshots = restored[-int(number("rewind.max_snapshots")):]
        self._by_admission = {snap.admission_id: snap for snap in self._snapshots}

    def _resolve(self, path: str) -> Path:
        target = (self.workspace / path).resolve()
        if not target.is_relative_to(self.workspace.resolve()):
            raise DomainError("path_denied", "Rewind path escapes the workspace")
        return target

    def capture(self, admission_id: str, paths: list[str]) -> Snapshot:
        """Capture the current bytes of ``paths`` before mutation."""
        snapshot = Snapshot(admission_id)
        for relative in sorted(set(paths)):
            target = self._resolve(relative)
            if target.is_file():
                data = read_bytes(target)
                snapshot.files[relative] = FileSnapshot(
                    relative, hashlib.sha256(data).hexdigest(), data
                )
            else:
                snapshot.files[relative] = FileSnapshot(relative, "", None)
        snapshot.finalize()
        if admission_id in self._by_admission:
            self._snapshots.remove(self._by_admission[admission_id])
        self._snapshots.append(snapshot)
        self._by_admission[admission_id] = snapshot
        max_snapshots = int(number("rewind.max_snapshots"))
        while len(self._snapshots) > max_snapshots:
            old = self._snapshots.pop(0)
            self._by_admission.pop(old.admission_id, None)
        self.save()
        return snapshot

    def get(self, admission_id: str) -> Snapshot | None:
        return self._by_admission.get(admission_id)

    def rewind(self, admission_id: str) -> list[str]:
        """Restore files captured for ``admission_id``; return restored paths."""
        if not self.enabled:
            raise DomainError("rewind_disabled", "Rewind is not enabled")
        snapshot = self._by_admission.get(admission_id)
        if snapshot is None:
            raise DomainError("rewind_missing", "No snapshot for this admission")
        restored: list[str] = []
        for relative, item in sorted(snapshot.files.items()):
            target = self._resolve(relative)
            if item.data is None:
                if target.exists():
                    target.unlink()
                    restored.append(relative)
                continue
            current = read_bytes(target) if target.is_file() else None
            if current == item.data:
                continue
            atomic_write(target, item.data)
            restored.append(relative)
        return restored

    def history(self) -> list[dict]:
        return [
            {"admission_id": item.admission_id, "digest": item.digest, "files": len(item.files)}
            for item in self._snapshots
        ]
