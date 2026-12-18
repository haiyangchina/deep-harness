"""Tests for evidence-ledger extraction and cache observability."""

import json

from deep_harness.domain.cache_metrics import CacheMeter, CacheObservation
from deep_harness.domain.evidence_ledger import extract_evidence


def test_evidence_ledger_keeps_path_line_and_exit_codes():
    messages = [
        {
            "role": "tool", "name": "search_files", "tool_call_id": "c1",
            "content": json.dumps({
                "matches": [{"path": "src/a.py", "line": 12, "text": "def run()"}]
            }),
        },
        {
            "role": "tool", "name": "terminal", "tool_call_id": "c2",
            "content": json.dumps({"exit_code": 0, "stdout": "ok"}),
        },
        {
            "role": "tool", "name": "read_files", "tool_call_id": "c3",
            "content": json.dumps({"files": [{
                "path": "src/a.py", "first_line": 1, "last_line": 40, "sha256": "abcdef123456"
            }]}),
        },
    ]
    ledger = extract_evidence(messages, limit_chars=500)
    assert "src/a.py:12" in ledger
    assert "exit 0" in ledger
    assert "abcdef12" in ledger
    assert "def run()" not in ledger


def test_evidence_ledger_respects_char_limit():
    messages = [
        {"role": "tool", "name": "terminal", "content": json.dumps({"exit_code": i})}
        for i in range(50)
    ]
    ledger = extract_evidence(messages, limit_chars=40)
    assert len(ledger) <= 40


def test_cache_observation_hit_and_invalidation():
    hit = CacheObservation("abc", "abc")
    assert hit.hit and hit.invalidation is None
    miss = CacheObservation("abc", "xyz", "tool_order_changed")
    assert not miss.hit and miss.invalidation == "tool_order_changed"
    assert miss.as_dict()["invalidation"] == "tool_order_changed"


def test_cache_meter_hit_rate_and_causes():
    meter = CacheMeter()
    meter.observe("a")  # no previous prefix: not a hit
    meter.observe("a")  # stable prefix: hit
    meter.observe("b", caused_by="model_switch")  # invalidated
    assert meter.hit_rate == 1 / 3
    summary = meter.summary()
    assert summary["hits"] == 1
    assert summary["invalidations"] == {"model_switch": 1}
