"""experiments 包的离线测试；不起子进程、不访问集群、不写证据目录。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from experiments import analysis, batch, continuity, manifest as manifest_module
from experiments.__main__ import main


def _manifest(**overrides):
    """构造一份合法 manifest，可按需覆盖字段。"""
    values = {
        "experiment_id": "E01-B0",
        "mode": "fixed",
        "version": "v1.6.3",
        "image_digest": "sha256:" + "a" * 64,
        "params_sha256": "b" * 64,
        "manifest_sha256": "c" * 64,
        "load_params": {"plan": "smoke", "rps": 2},
        "node_budget": {"workers": 2, "cpuMilli": 1800},
        "load_location": "pod/checkout-abc",
        "files": ["records/load.jsonl"],
    }
    values.update(overrides)
    return manifest_module.build(**values)


class EntryPointTest(unittest.TestCase):
    def test_without_arguments_exits_with_usage_error(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as caught:
                main([])
        self.assertEqual(caught.exception.code, 2)

    def test_missing_matrix_reports_usage_error(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            code = main(["run", "--matrix", "does/not/exist.json",
                         "--output-dir", "out"])
        self.assertEqual(code, 2)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["command"], "experiments.run")
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")

    def test_analyze_without_records_reports_usage_error(self):
        with tempfile.TemporaryDirectory() as directory:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(["analyze",
                             "--records-dir", str(Path(directory) / "missing"),
                             "--output-dir", str(Path(directory) / "out")])
            self.assertEqual(code, 2)
            payload = json.loads(stdout.getvalue())
            self.assertFalse(payload["ok"])


class ManifestTest(unittest.TestCase):
    def test_build_keeps_every_declared_field(self):
        built = _manifest()
        self.assertEqual(set(built), set(manifest_module.MANIFEST_FIELDS))

    def test_three_group_comparison_fields_include_hashes(self):
        self.assertIn("paramsSha256", manifest_module.MANIFEST_FIELDS)
        self.assertIn("manifestSha256", manifest_module.MANIFEST_FIELDS)

    def test_blank_text_field_is_rejected(self):
        for field, value in (("experiment_id", ""), ("mode", "   "),
                             ("load_location", ""), ("image_digest", "")):
            with self.subTest(field=field):
                with self.assertRaises(manifest_module.ManifestError):
                    _manifest(**{field: value})

    def test_empty_object_and_list_are_rejected(self):
        with self.assertRaises(manifest_module.ManifestError):
            _manifest(load_params={})
        with self.assertRaises(manifest_module.ManifestError):
            _manifest(files=[""])

    def test_strategy_differences_do_not_fail_validation(self):
        base = _manifest()
        other = _manifest(mode="hpa", params_sha256="d" * 64, manifest_sha256="e" * 64)
        manifest_module.validate([base, other])

    def test_condition_mismatch_is_reported_with_field_and_group(self):
        base = _manifest()
        drifted = _manifest(load_location="pod/checkout-other")
        with self.assertRaises(manifest_module.ManifestError) as caught:
            manifest_module.validate([base, drifted])
        message = str(caught.exception)
        self.assertIn("loadLocation", message)
        self.assertIn("E01-B0", message)

    def test_identity_ignores_strategy_fields(self):
        base = _manifest()
        other = _manifest(mode="autoscaler", params_sha256="d" * 64)
        self.assertEqual(manifest_module.identity(base), manifest_module.identity(other))

    def test_identity_changes_when_conditions_change(self):
        self.assertNotEqual(manifest_module.identity(_manifest()),
                            manifest_module.identity(_manifest(version="v1.7.0")))


class MatrixTest(unittest.TestCase):
    def _write(self, directory, payload):
        path = Path(directory) / "matrix.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _valid(self):
        return {
            "experimentId": "E01",
            "conditions": {"version": "v1.6.3", "imageDigest": "sha256:" + "a" * 64,
                           "loadParams": {"rps": 2}, "nodeBudget": {"workers": 2},
                           "loadLocation": "pod/checkout-abc"},
            "runs": [
                {"label": "B0", "mode": "fixed", "paramsSha256": "b" * 64,
                 "manifestSha256": "c" * 64, "recordsDir": "rec/b0"},
                {"label": "B1", "mode": "hpa", "paramsSha256": "d" * 64,
                 "manifestSha256": "e" * 64, "recordsDir": "rec/b1"},
            ],
        }

    def test_valid_matrix_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            loaded = batch.load_matrix(self._write(directory, self._valid()))
        self.assertEqual(loaded["experimentId"], "E01")
        self.assertEqual([run["label"] for run in loaded["runs"]], ["B0", "B1"])

    def test_missing_top_level_field_is_rejected(self):
        payload = self._valid()
        payload.pop("runs")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(batch.MatrixError):
                batch.load_matrix(self._write(directory, payload))

    def test_duplicate_labels_are_rejected(self):
        payload = self._valid()
        payload["runs"][1]["label"] = "B0"
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(batch.MatrixError):
                batch.load_matrix(self._write(directory, payload))

    def test_run_without_hashes_is_rejected(self):
        payload = self._valid()
        payload["runs"][0].pop("paramsSha256")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(batch.MatrixError):
                batch.load_matrix(self._write(directory, payload))

    def test_empty_runs_is_rejected(self):
        payload = self._valid()
        payload["runs"] = []
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(batch.MatrixError):
                batch.load_matrix(self._write(directory, payload))


class InvokeCliTest(unittest.TestCase):
    def test_timeout_returns_structured_failure(self):
        import subprocess
        original = subprocess.run
        subprocess.run = Mock(side_effect=subprocess.TimeoutExpired(["cli"], 5))
        try:
            result = batch.invoke_cli(("status",), timeout=5)
        finally:
            subprocess.run = original
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "timeout")

    def test_non_json_stdout_is_rejected(self):
        import subprocess
        completed = Mock(returncode=0, stdout="not json at all", stderr="")
        original = subprocess.run
        subprocess.run = Mock(return_value=completed)
        try:
            result = batch.invoke_cli(("status",), timeout=5)
        finally:
            subprocess.run = original
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "invalid_stdout")

    def test_ok_false_payload_marks_failure(self):
        import subprocess
        completed = Mock(returncode=0,
                         stdout=json.dumps({"ok": False, "error": {"code": "runtime"}}),
                         stderr="")
        original = subprocess.run
        subprocess.run = Mock(return_value=completed)
        try:
            result = batch.invoke_cli(("deploy", "fixed"), timeout=5)
        finally:
            subprocess.run = original
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "runtime")

    def test_success_is_ok(self):
        import subprocess
        completed = Mock(returncode=0,
                         stdout=json.dumps({"ok": True, "command": "status"}), stderr="")
        original = subprocess.run
        subprocess.run = Mock(return_value=completed)
        try:
            result = batch.invoke_cli(("status",), timeout=5)
        finally:
            subprocess.run = original
        self.assertTrue(result["ok"])
        self.assertEqual(result["exitCode"], 0)


class ContinuityAnalyzeTest(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
