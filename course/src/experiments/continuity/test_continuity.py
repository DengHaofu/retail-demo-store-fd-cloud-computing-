"""连续性归因的离线测试；不访问集群。"""
import json
import tempfile
import unittest
from pathlib import Path

from experiments import continuity


class ContinuityAnalyzeTest(unittest.TestCase):
    def test_c1_and_c2_have_separate_trigger_windows_and_adjacent_totals(self):
        def ts(second):
            return f"2026-01-01T00:00:{second:02d}Z"

        def scale(second, old, new):
            return {"record": "events", "category": "scaling", "source": "scale",
                    "service": "carts", "at": ts(second), "from": old, "to": new}

        events = [scale(32, 2, 1), scale(10, 1, 2),
                  {"record": "events", "category": "scaling", "source": "kubernetes",
                   "service": "carts", "ts": ts(11)},
                  {"record": "events", "category": "podLifecycle",
                   "service": "catalog", "ts": ts(12), "podUid": "another-service"}]
        rows = [{"record": "load", "windowIndex": i, "issued": 10, "completed": 10,
                 "window": {"start": ts(i * 10), "end": ts(i * 10 + 10), "valid": True},
                 "results": {"timeout": int(i == 3)}, "latencyMs": {"p95": i + 50}}
                for i in range(5)]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name, data in (("events", events), ("load", rows)):
                (root / f"{name}.jsonl").write_text(
                    "".join(json.dumps(row) + "\n" for row in data), encoding="utf-8")
            result = continuity.analyze(root)
        up, down = result["transitions"]
        self.assertEqual(result["lifecycleCount"], 0)
        self.assertEqual(result["trigger"], up["trigger"])
        self.assertEqual(up["window"]["windowIndex"], 1)
        self.assertEqual(up["before"]["windows"], 1)
        self.assertEqual(up["after"]["windows"], 1)
        self.assertEqual(up["after"]["failures"], 0)
        self.assertEqual(up["after"], down["before"])
        self.assertEqual(down["window"]["results"]["timeout"], 1)
        self.assertEqual(down["window"]["latencyMs"]["p95"], 53)
        self.assertEqual(down["after"]["windows"], 1)

    def test_bad_boundary_is_retained_but_cannot_be_attributed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._records(directory)
            path = root / "load.jsonl"
            path.write_text(path.read_text(encoding="utf-8").replace(
                "2026-01-01T00:00:15+00:00", "bad"), encoding="utf-8")
            result = continuity.analyze(root)
        self.assertIsNone(result["before"])
        self.assertEqual(result["windows"][0]["end"], "bad")
        self.assertIsNone(result["transitions"][0]["window"])

    def _records(self, directory):
        root = Path(directory)
        load = [
            {"record": "load", "windowIndex": 0, "phase": "baseline",
             "window": {"start": "2026-01-01T00:00:00+00:00",
                        "end": "2026-01-01T00:00:15+00:00", "valid": True},
             "issued": 10, "completed": 10,
             "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                         "timeout": 0, "connectError": 0}},
            {"record": "load", "windowIndex": 1, "phase": "step",
             "window": {"start": "2026-01-01T00:00:30+00:00",
                        "end": "2026-01-01T00:00:45+00:00", "valid": True},
             "issued": 20, "completed": 18,
             "results": {"success": 18, "http4xx": 0, "http5xx": 1,
                         "timeout": 1, "connectError": 0}},
        ]
        (root / "load.jsonl").write_text(
            "\n".join(json.dumps(row) for row in load) + "\n", encoding="utf-8")
        events = [
            {"record": "events", "category": "scaling", "ts": "2026-01-01T00:00:20+00:00",
             "service": "carts", "from": 1, "to": 2, "trigger": "scale-observed"},
            {"record": "events", "category": "podLifecycle", "ts": "2026-01-01T00:00:21+00:00",
             "reason": "Created", "pod": "carts-abc", "podUid": "uid-1", "service": "carts"},
        ]
        (root / "events.jsonl").write_text(
            "\n".join(json.dumps(row) for row in events) + "\n", encoding="utf-8")

    def test_windows_split_around_trigger(self):
        with tempfile.TemporaryDirectory() as directory:
            self._records(directory)
            result = continuity.analyze(Path(directory))
        self.assertEqual(result["trigger"]["service"], "carts")
        self.assertEqual(result["before"]["windows"], 1)
        self.assertEqual(result["after"]["windows"], 1)
        self.assertEqual(result["after"]["failures"], 2)
        self.assertEqual(result["lifecycleCount"], 1)

    def test_missing_trigger_reports_without_attribution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._records(directory)
            (root / "events.jsonl").unlink()
            result = continuity.analyze(root)
        self.assertIsNone(result["triggerAt"])
        self.assertIsNone(result["before"])
        self.assertIn("no trigger time", result["note"])

    def test_analyze_requires_load_records(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                continuity.analyze(Path(directory))


class ContinuityTriggerTest(unittest.TestCase):
    """手动触发与观测触发时刻的取舍。"""

    def test_continuity_reads_scale_at_field(self):
        """scale 的真实触发消息用 at，不是 ts；必须能读出触发时刻。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "events.jsonl").write_text(json.dumps({
                "record": "events", "category": "scaling", "source": "scale",
                "at": "2026-01-01T00:00:20+00:00", "service": "carts",
                "from": 1, "to": 2, "by": "cli scale"}) + "\n", encoding="utf-8")
            (root / "load.jsonl").write_text(json.dumps({
                "record": "load", "windowIndex": 0, "phase": "baseline",
                "window": {"start": "2026-01-01T00:00:00+00:00",
                           "end": "2026-01-01T00:00:15+00:00", "valid": True},
                "issued": 10, "completed": 10,
                "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                            "timeout": 0, "connectError": 0}}) + "\n",
                encoding="utf-8")
            result = continuity.analyze(root)
        self.assertIsNotNone(result["triggerAt"], "scale 的 at 字段没被读到")
        self.assertIsNotNone(result["before"])

    def test_manual_trigger_preferred_over_observed(self):
        """手动触发优先于观测到的伸缩，避免误用较晚的观测时刻。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [
                {"record": "events", "category": "scaling", "source": "kubernetes",
                 "ts": "2026-01-01T00:00:30+00:00", "service": "carts"},
                {"record": "events", "category": "scaling", "source": "scale",
                 "at": "2026-01-01T00:00:20+00:00", "service": "carts"},
            ]
            (root / "events.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            (root / "load.jsonl").write_text(json.dumps({
                "record": "load", "windowIndex": 0, "phase": "baseline",
                "window": {"start": "2026-01-01T00:00:00+00:00",
                           "end": "2026-01-01T00:00:15+00:00", "valid": True},
                "issued": 10, "completed": 10,
                "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                            "timeout": 0, "connectError": 0}}) + "\n",
                encoding="utf-8")
            result = continuity.analyze(root, service="carts")
        self.assertEqual(result["trigger"]["source"], "scale")
        self.assertTrue(result["triggerAt"].startswith("2026-01-01T00:00:20"))


class ContinuityServiceScopeTest(unittest.TestCase):
    """P1-5：指定 service 时不得跨服务误归因。"""

    def _write(self, root, events):
        (root / "events.jsonl").write_text(
            "\n".join(json.dumps(row) for row in events) + "\n", encoding="utf-8")
        (root / "load.jsonl").write_text(json.dumps({
            "record": "load", "windowIndex": 0, "phase": "baseline",
            "window": {"start": "2026-01-01T00:00:00+00:00",
                       "end": "2026-01-01T00:00:15+00:00", "valid": True},
            "issued": 10, "completed": 10,
            "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                        "timeout": 0, "connectError": 0}}) + "\n",
            encoding="utf-8")

    def test_other_service_trigger_is_not_attributed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write(root, [
                {"record": "events", "category": "scaling", "source": "scale",
                 "at": "2026-01-01T00:00:20+00:00", "service": "catalog",
                 "from": 1, "to": 2},
            ])
            result = continuity.analyze(root, service="carts")
        self.assertIsNone(result["trigger"])
        self.assertIsNone(result["triggerAt"])
        self.assertIsNone(result["before"])
        self.assertIsNone(result["after"])

    def test_manual_trigger_of_service_wins_and_lifecycle_scoped(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write(root, [
                {"record": "events", "category": "scaling", "source": "kubernetes",
                 "ts": "2026-01-01T00:00:30+00:00", "service": "carts"},
                {"record": "events", "category": "scaling", "source": "scale",
                 "at": "2026-01-01T00:00:20+00:00", "service": "carts"},
                {"record": "events", "category": "podLifecycle",
                 "ts": "2026-01-01T00:00:21+00:00", "reason": "Created",
                 "pod": "carts-abc", "podUid": "uid-c1", "service": "carts"},
                {"record": "events", "category": "podLifecycle",
                 "ts": "2026-01-01T00:00:19+00:00", "reason": "Created",
                 "pod": "catalog-abc", "podUid": "uid-ca", "service": "catalog"},
            ])
            result = continuity.analyze(root, service="carts")
        self.assertEqual(result["trigger"]["source"], "scale")
        self.assertTrue(result["triggerAt"].startswith("2026-01-01T00:00:20"))
        self.assertEqual(result["lifecycleCount"], 1)
        self.assertEqual(result["lifecycle"][0]["podUid"], "uid-c1")

    def test_observed_trigger_fallback_when_no_manual(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._write(root, [
                {"record": "events", "category": "scaling", "source": "kubernetes",
                 "ts": "2026-01-01T00:00:30+00:00", "service": "carts"},
            ])
            result = continuity.analyze(root, service="carts")
        self.assertIsNotNone(result["triggerAt"])
        self.assertTrue(result["triggerAt"].startswith("2026-01-01T00:00:30"))


if __name__ == '__main__':
    unittest.main()
