"""共享时间与负载投影的离线契约。"""
import unittest
from datetime import datetime, timezone

from experiments.records import load_window, parse_ts


class RecordTest(unittest.TestCase):
    def test_timestamp_requires_explicit_zone(self):
        expected = datetime(2026, 1, 1, tzinfo=timezone.utc)
        for suffix in ("Z", "+00:00"):
            self.assertEqual(parse_ts("2026-01-01T00:00:00" + suffix), expected)
        for value in (None, "", "bad", "2026-01-01", "2026-01-01T00:00:00"):
            with self.subTest(value=value):
                self.assertIsNone(parse_ts(value))

    def test_missing_values_stay_missing(self):
        item = load_window({"window": {"valid": False, "reason": "incomplete"},
                            "results": {"timeout": 0}, "latencyMs": {"p95": 52}})
        self.assertFalse(item["valid"])
        self.assertEqual(item["reason"], "incomplete")
        self.assertEqual(item["results"]["timeout"], 0)
        self.assertIsNone(item["results"]["success"])
        self.assertIsNone(item["issued"])
        self.assertEqual(item["latencyMs"], {"p95": 52})
