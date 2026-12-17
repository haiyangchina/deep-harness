"""Reusable language-server process pool with idle eviction and restart backoff.

Each pooled process is keyed by (workspace root, language, command). Requests
are serialized per server; dead servers are evicted and restarted with a
bounded restart budget. Everything degrades to ``None`` so callers keep the
syntax/text fallback.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

from deep_harness.application.process_environment import command_environment
from deep_harness.application.shell import stop_tree
from deep_harness.infrastructure.lsp import (
    LANGUAGES,
    OPERATIONS,
    Stdio,
    configured_server,
    locations,
    read_document,
)
from deep_harness.infrastructure.windows_job import WindowsJob
from deep_harness.server_config import number, setting


def _pool_settings() -> dict:
    return {
        "enabled": bool(setting("lsp_pool.enabled")),
        "max_servers": int(number("lsp_pool.max_servers")),
        "idle_seconds": float(number("lsp_pool.idle_seconds")),
        "max_restarts": int(number("lsp_pool.max_restarts")),
        "request_timeout_seconds": float(number("lsp_pool.request_timeout_seconds")),
    }


@dataclass
class _Server:
    key: tuple
    process: object
    stdio: Stdio
    job: object = None
    last_used: float = field(default_factory=time.monotonic)
    failed: bool = False
    restarts: int = 0
    backoff_until: float = 0.0


class LanguageServerPool:
    def __init__(self, settings: dict | None = None):
        self.settings = settings or _pool_settings()
        self._servers: dict[tuple, _Server] = {}
        self._locks: dict[tuple, asyncio.Lock] = {}
        self._lock = asyncio.Lock()
        self._failures: dict[tuple, int] = {}

    async def _close(self, server: _Server):
        try:
            if server.job is not None:
                server.job.close()
            process = server.process
            if process is not None and process.returncode is None:
                await stop_tree(process)
            elif server.job is not None:
                await process.wait()
        except (OSError, ProcessLookupError, AttributeError):
            pass

    async def close(self):
        async with self._lock:
            servers = list(self._servers.values())
            self._servers.clear()
        for server in servers:
            await self._close(server)

    async def _reap(self, now: float):
        idle = self.settings["idle_seconds"]
        for key, server in list(self._servers.items()):
            if server.process.returncode is not None or now - server.last_used > idle:
                self._servers.pop(key, None)
                await self._close(server)

    async def _evict_one(self):
        if not self._servers:
            return
        key = min(self._servers, key=lambda item: self._servers[item].last_used)
        server = self._servers.pop(key)
        await self._close(server)

    async def _start(self, key, root: Path, command: list[str], language: str):
        options = (
            {"creationflags": subprocess.CREATE_NO_WINDOW}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        timeout = self.settings["request_timeout_seconds"]
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=root,
                env=command_environment(),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                **options,
            )
            job = WindowsJob(process.pid) if os.name == "nt" else None
            stdio = Stdio(process)
            await stdio.request(
                1,
                "initialize",
                {
                    "processId": os.getpid(),
                    "rootUri": root.as_uri(),
                    "capabilities": {},
                    "workspaceFolders": [{"uri": root.as_uri(), "name": root.name}],
                },
            )
            await stdio.send({"method": "initialized", "params": {}})
        return _Server(key=key, process=process, stdio=stdio, job=job)

    async def _acquire(self, key, root: Path, command: list[str], language: str) -> _Server | None:
        now = time.monotonic()
        async with self._lock:
            await self._reap(now)
            existing = self._servers.get(key)
            if existing is not None:
                if existing.process.returncode is None:
                    existing.last_used = now
                    return existing
                self._servers.pop(key, None)
                await self._close(existing)
                existing = None
            if existing is None:
                if self._failures.get(key, 0) > self.settings["max_restarts"]:
                    return None
                while len(self._servers) >= self.settings["max_servers"]:
                    await self._evict_one()
                try:
                    server = await self._start(key, root, command, language)
                except (OSError, EOFError, ValueError, TypeError, TimeoutError, UnicodeError):
                    self._failures[key] = self._failures.get(key, 0) + 1
                    return None
                self._failures[key] = 0
                self._servers[key] = server
                return server
        return None

    async def reap(self, now: float | None = None):
        async with self._lock:
            await self._reap(time.monotonic() if now is None else now)

    async def _request(self, server: _Server, root: Path, current: Path, arguments, candidate):
        language = LANGUAGES.get(current.suffix.lower())
        timeout = self.settings["request_timeout_seconds"]
        version = int(time.time() * 1000) % 1_000_000
        async with asyncio.timeout(timeout):
            data = await asyncio.to_thread(read_document, current)
            if len(data) > 262144:
                return None
            document = {"uri": current.as_uri()}
            await server.stdio.send(
                {
                    "method": "textDocument/didOpen",
                    "params": {
                        "textDocument": {
                            **document,
                            "languageId": language,
                            "version": version,
                            "text": data.decode("utf-8"),
                        }
                    },
                }
            )
            params = {"textDocument": document}
            if arguments.operation == "symbols":
                params = {"query": arguments.query}
            elif arguments.operation in {"references", "definition"}:
                params["position"] = {"line": arguments.line - 1, "character": arguments.character}
                if arguments.operation == "references":
                    params["context"] = {"includeDeclaration": True}
            try:
                response = await server.stdio.request(2, OPERATIONS[arguments.operation], params)
            except (EOFError, ValueError, TypeError):
                if arguments.operation == "diagnostics":
                    response = await server.stdio.request(
                        2, OPERATIONS[arguments.operation], params
                    )
                else:
                    raise
            if await asyncio.to_thread(read_document, current) != data:
                return None
            return locations(response, root, current, candidate, arguments.operation)

    async def navigate(self, root: Path, current: Path, arguments, candidate):
        if not self.settings["enabled"]:
            return None
        language = LANGUAGES.get(current.suffix.lower())
        command = configured_server(language) if language else None
        if not command:
            return None
        resolved_root = await asyncio.to_thread(root.resolve)
        key = (str(resolved_root), language, tuple(command))
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            server = await self._acquire(key, root, command, language)
            if server is None:
                return None
            try:
                result = await self._request(server, root, current, arguments, candidate)
                server.last_used = time.monotonic()
                return result
            except (OSError, EOFError, ValueError, TypeError, TimeoutError, UnicodeError):
                async with self._lock:
                    stale = self._servers.pop(key, None)
                    if stale is not None:
                        self._failures[key] = self._failures.get(key, 0) + 1
                        await self._close(stale)
                return None


_DEFAULT_POOL: LanguageServerPool | None = None


def default_pool() -> LanguageServerPool:
    global _DEFAULT_POOL
    if _DEFAULT_POOL is None:
        _DEFAULT_POOL = LanguageServerPool()
    return _DEFAULT_POOL


async def close_default_pool():
    global _DEFAULT_POOL
    if _DEFAULT_POOL is not None:
        await _DEFAULT_POOL.close()
        _DEFAULT_POOL = None
