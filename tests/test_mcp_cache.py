"""MCP discovery caching keeps dispatch re-checks fresh."""

from types import SimpleNamespace

from deep_harness.domain.mcp_cache import DiscoveryCache


def test_cache_is_bound_to_configuration():
    cache = DiscoveryCache(ttl_seconds=30)
    config = SimpleNamespace(model_dump=lambda mode: {"url": "https://a"})
    key = cache.key("search", config)
    cache.put(key, "hash-1", {"tool": 1}, now=1000.0)
    assert cache.get(key, "hash-1", now=1010.0) == {"tool": 1}
    assert cache.get(key, "hash-2", now=1010.0) is None


def test_cache_expires_after_ttl():
    cache = DiscoveryCache(ttl_seconds=30)
    config = SimpleNamespace(model_dump=lambda mode: {"url": "https://a"})
    key = cache.key("search", config)
    cache.put(key, "h", {"tool": 1}, now=1000.0)
    assert cache.get(key, "h", now=1029.0) == {"tool": 1}
    assert cache.get(key, "h", now=1031.0) is None


def test_cache_respects_server_ttl_hint():
    cache = DiscoveryCache(ttl_seconds=30)
    key = "k"
    cache.put(key, "h", {"tool": 1}, now=1000.0, ttl_ms=2000)
    assert cache.get(key, "h", now=1001.0) == {"tool": 1}
    assert cache.get(key, "h", now=1004.0) is None


def test_invalidation():
    cache = DiscoveryCache(ttl_seconds=30)
    cache.put("a", "h", {"t": 1}, now=1000.0)
    cache.put("b", "h", {"t": 2}, now=1000.0)
    cache.invalidate("a")
    assert cache.get("a", "h", now=1001.0) is None
    assert cache.get("b", "h", now=1001.0) == {"t": 2}
    cache.invalidate()
    assert cache.get("b", "h", now=1001.0) is None
