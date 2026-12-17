"""记录统计与窗口对齐的离线测试；不访问集群。"""
import json
import tempfile
import unittest
from pathlib import Path

from experiments import analysis


class AnalysisTest(unittest.TestCase):
    """analysis 的窗口对齐与导出；只用离线记录，不访问集群。"""

    def _records(self, directory):
        root = Path(directory)
        load = [
            {"record": "load", "windowIndex": 0, "phase": "baseline",
             "window": {"start": "2026-01-01T00:00:00+00:00",
                        "end": "2026-01-01T00:00:15+00:00",
                        "seconds": 15.0, "valid": True},
             "targetArrivals": 10, "issued": 10, "completed": 10, "unissued": 0,
             "ordersCreated": 1,
             "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                         "timeout": 0, "connectError": 0}},
            {"record": "load", "windowIndex": 1, "phase": "step",
             "window": {"start": "2026-01-01T00:00:15+00:00",
                        "end": "2026-01-01T00:00:30+00:00",
                        "seconds": 15.0, "valid": False,
                        "reason": "executor failed"},
             "targetArrivals": 20, "issued": 0, "completed": 0, "unissued": 20,
             "ordersCreated": 0,
             "results": {"success": 0, "http4xx": 0, "http5xx": 0,
                         "timeout": 0, "connectError": 0}},
        ]
        (root / "load.jsonl").write_text(
            "\n".join(json.dumps(row) for row in load) + "\n", encoding="utf-8")
        cluster = [
            {"record": "cluster", "kind": "service", "service": "carts",
             "target": True, "ts": "2026-01-01T00:00:15+00:00",
             "window": {"start": "2026-01-01T00:00:00+00:00",
                        "end": "2026-01-01T00:00:15+00:00",
                        "seconds": 15.0, "valid": True},
             "qps": {"value": 2.0, "valid": True}},
            {"record": "cluster", "kind": "service", "service": "ui",
             "target": False, "ts": "2026-01-01T00:00:15+00:00",
             "window": {"start": "2026-01-01T00:00:00+00:00",
                        "end": "2026-01-01T00:00:15+00:00",
                        "seconds": 15.0, "valid": True},
             "qps": {"value": None, "valid": False}},
        ]
        (root / "cluster.jsonl").write_text(
            "\n".join(json.dumps(row) for row in cluster) + "\n", encoding="utf-8")
        (root / "events.jsonl").write_text("", encoding="utf-8")
        return root

    def test_invalid_windows_are_not_counted_as_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            result = analysis.analyze(self._records(directory))
        totals = result["load"]["totals"]
        self.assertEqual(totals["validWindows"], 1)
        self.assertEqual(totals["invalidWindows"], 1)
        # 无效窗口的 0 值不参与合计。
        self.assertEqual(totals["issued"], 10)
        self.assertEqual(totals["success"], 10)

    def test_non_target_service_has_no_qps(self):
        with tempfile.TemporaryDirectory() as directory:
            result = analysis.analyze(self._records(directory))
        services = result["cluster"]["services"]
        self.assertEqual(services["carts"]["qps"]["count"], 1)
        self.assertEqual(services["ui"]["qps"]["count"], 0)
        self.assertIsNone(services["ui"]["qps"]["mean"])

    def test_analyze_requires_load_records(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                analysis.analyze(Path(directory))

    def test_summarize_writes_csv_and_skips_plots_on_demand(self):
        with tempfile.TemporaryDirectory() as directory:
            records = self._records(directory)
            result = analysis.analyze(records)
            written = analysis.summarize(result, output_dir=Path(directory) / "out",
                                         plots=False)
        names = sorted(path.name for path in written)
        self.assertIn("summary.json", names)
        self.assertIn("load-windows.csv", names)
        self.assertIn("cluster-services.csv", names)
        # plots=False 时不写 PNG，也不要求安装 matplotlib。
        self.assertFalse([name for name in names if name.endswith(".png")])

    def test_invalid_window_row_leaves_numbers_blank(self):
        with tempfile.TemporaryDirectory() as directory:
            records = self._records(directory)
            result = analysis.analyze(records)
            written = analysis.summarize(result, output_dir=Path(directory) / "out",
                                         plots=False)
            csv_path = next(path for path in written if path.name == "load-windows.csv")
            rows = csv_path.read_text(encoding="utf-8").splitlines()
        invalid = next(row for row in rows if ",step," in row)
        self.assertIn(",False,executor failed,", invalid)
        # 无效行的数值列留空，不写 0。
        tail = invalid.split("executor failed,")[1]
        self.assertTrue(tail.startswith(",,,,,"), tail)


class AnalysisAlignmentTest(unittest.TestCase):
    """采样错位与行序对窗口有效性的影响。"""

    def test_offset_sampling_still_aligns(self):
        """load [0,15) 对 cluster [1,16)：交集非空即算覆盖，不能全判缺失。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "load.jsonl").write_text(
                "\n".join(json.dumps({
                    "record": "load", "windowIndex": index, "phase": "baseline",
                    "window": {"start": start, "end": end, "valid": True},
                    "issued": 10, "completed": 10,
                    "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                                "timeout": 0, "connectError": 0}})
                    for index, (start, end) in enumerate([
                        ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:15+00:00"),
                        ("2026-01-01T00:00:15+00:00", "2026-01-01T00:00:30+00:00")]))
                + "\n", encoding="utf-8")
            (root / "cluster.jsonl").write_text(
                "\n".join(json.dumps({
                    "record": "cluster", "kind": "service", "service": "carts",
                    "target": True, "ts": end,
                    "window": {"start": start, "end": end, "valid": True},
                    "qps": {"value": 2.0, "valid": True}})
                    for start, end in [
                        ("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:16+00:00"),
                        ("2026-01-01T00:00:16+00:00", "2026-01-01T00:00:31+00:00")])
                + "\n", encoding="utf-8")
            (root / "events.jsonl").write_text("", encoding="utf-8")
            result = analysis.analyze(root)
        self.assertGreater(result["alignment"]["withCluster"], 0,
                           "错开 1 秒就判全部缺失")

    def test_window_validity_independent_of_row_order(self):
        """同一窗口的服务行与预算行有效性不同时，结论不能随行序变化。"""
        results = []
        for rows in (
                [{"kind": "service", "service": "carts", "valid": True},
                 {"kind": "budget", "valid": False, "reason": "no usage"}],
                [{"kind": "budget", "valid": False, "reason": "no usage"},
                 {"kind": "service", "service": "carts", "valid": True}]):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "load.jsonl").write_text(json.dumps({
                    "record": "load", "windowIndex": 0, "phase": "baseline",
                    "window": {"start": "2026-01-01T00:00:00+00:00",
                               "end": "2026-01-01T00:00:15+00:00", "valid": True},
                    "issued": 10, "completed": 10,
                    "results": {"success": 10, "http4xx": 0, "http5xx": 0,
                                "timeout": 0, "connectError": 0}}) + "\n",
                    encoding="utf-8")
                cluster = []
                for row in rows:
                    entry = {"record": "cluster", "ts": "2026-01-01T00:00:15+00:00",
                             "window": {"start": "2026-01-01T00:00:00+00:00",
                                        "end": "2026-01-01T00:00:15+00:00",
                                        "valid": row["valid"]}}
                    if row.get("reason"):
                        entry["window"]["reason"] = row["reason"]
                    if row["kind"] == "service":
                        entry.update({"kind": "service", "service": row["service"],
                                      "target": True, "qps": {"value": 2.0}})
                    else:
                        entry["kind"] = "budget"
                    cluster.append(entry)
                (root / "cluster.jsonl").write_text(
                    "\n".join(json.dumps(r) for r in cluster) + "\n", encoding="utf-8")
                (root / "events.jsonl").write_text("", encoding="utf-8")
                results.append(analysis.analyze(root)["cluster"]["validWindows"])
        self.assertEqual(results[0], results[1], "窗口有效性随行序变化")


if __name__ == '__main__':
    unittest.main()
