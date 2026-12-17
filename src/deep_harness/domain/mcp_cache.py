"""Discovery caching policy for MCP tool catalogs.

The MCP 2026-07-28 spec makes list results cacheable via ``ttlMs`` and
``cacheScope``. This module implements the host-side policy: catalog discovery
may be reused for a bounded TTL when the server configuration is unchanged,
while schema re-checking before each tool dispatch always stays fresh.
"""

import time
from dataclasses import dataclass

from deep_harness.domain.identity import fingerprint


@dataclass(frozen=True)
class CatalogCacheEntry:
    catalog: dict
    expires_at: float
    config_hash: str

    def valid(self, *, now=None, config_hash: str) -> bool:
        current = time.monotonic() if now is None else now
        return self.config_hash == config_hash and current < self.expires_at


class DiscoveryCache:
    """TTL + configuration-bound cache for read-only catalog discovery."""

    def __init__(self, *, ttl_seconds: float):
        if ttl_seconds <= 0:
            raise ValueError("MCP discovery cache TTL must be positive")
        self.ttl_seconds = ttl_seconds
        self._entries: dict[str, CatalogCacheEntry] = {}

    def key(self, server_name: str, config) -> str:
        """Cache key binds name to the exact server configuration."""
        serializable = config.model_dump(mode="json") if hasattr(config, "model_dump") else config
        return fingerprint({"server": server_name, "config": serializable})

    def get(self, key: str, config_hash: str, *, now=None) -> dict | None:
        entry = self._entries.get(key)
        if entry is None or not entry.valid(now=now, config_hash=config_hash):
            return None
        return entry.catalog

    def put(self, key: str, config_hash: str, catalog: dict, *, now=None, ttl_ms=None) -> None:
        current = time.monotonic() if now is None else now
        ttl = self.ttl_seconds if ttl_ms is None else min(self.ttl_seconds, max(0, ttl_ms) / 1000)
        self._entries[key] = CatalogCacheEntry(
            catalog=catalog,
            expires_at=current + ttl,
            config_hash=config_hash,
        )

    def invalidate(self, key: str | None = None) -> None:
        if key is None:
            self._entries.clear()
        else:
            self._entries.pop(key, None)
