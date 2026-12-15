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
                 "manifestSha256": "c" * 64, "recordsDir": "rec/b0",
                 "plan": "plans/b0.json"},
                {"label": "B1", "mode": "hpa", "paramsSha256": "d" * 64,
                 "manifestSha256": "e" * 64, "recordsDir": "rec/b1",
                 "plan": "plans/b1.json"},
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


class ReviewP1Test(unittest.TestCase):
    """A 在 PR #9 标记的 P1 回归测试；全部离线。"""

    # ---- P1-6: scale 写 at，观测写 ts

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

    # ---- P1-7: 采样周期错位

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


class CaptureCheckTest(unittest.TestCase):
    """P1-2：压测采集不完整时必须报失败，不能只看退出码。"""

    def _summary(self, **overrides):
        base = {"stoppedEarly": False, "windowsPlanned": 8, "windowsWritten": 8,
                "verification": {"consistent": True, "validWindows": 8,
                                 "problems": []}}
        base.update(overrides)
        return base

    def test_complete_capture_passes(self):
        self.assertIsNone(batch._check_capture(self._summary()))

    def test_zero_valid_windows_fails(self):
        problem = batch._check_capture(self._summary(verification={
            "consistent": True, "validWindows": 0, "problems": []}))
        self.assertIsNotNone(problem)

    def test_inconsistent_verification_fails(self):
        problem = batch._check_capture(self._summary(verification={
            "consistent": False, "validWindows": 3,
            "problems": ["window 0: invalid"]}))
        self.assertIsNotNone(problem)
        self.assertIn("inconsistent", problem)

    def test_missing_windows_fails(self):
        self.assertIsNotNone(batch._check_capture(
            self._summary(windowsWritten=5)))

    def test_stopped_early_fails(self):
        self.assertIsNotNone(batch._check_capture(
            self._summary(stoppedEarly=True)))

    def test_missing_summary_fails(self):
        self.assertIsNotNone(batch._check_capture({}))


class RetryIsolationTest(unittest.TestCase):
    """P1-4：每次尝试用独立目录，重试不追加上一次的窗口。"""

    def test_attempt_dirs_are_distinct(self):
        output = Path("out")
        first = batch._attempt_dir(output, "B0", 1)
        second = batch._attempt_dir(output, "B0", 2)
        self.assertNotEqual(first, second)
        self.assertNotEqual(first / "records", second / "records")

    def test_explicit_records_dir_wins(self):
        run = {"recordsDir": "custom/records"}
        self.assertEqual(batch._records_dir(run, Path("attempt")),
                         Path("custom/records"))

    def test_archive_collects_external_records(self):
        """P1-8：外部 recordsDir 的记录要收进归档，清单才能打开。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            external = root / "external" / "records"
            external.mkdir(parents=True)
            (external / "load.jsonl").write_text("{}\n", encoding="utf-8")
            (external.parent / "raw").mkdir()
            (external.parent / "raw" / "window-0000.log").write_text(
                "log", encoding="utf-8")
            attempt = root / "archive" / "B0" / "attempt-1"
            files = batch.collect_archive(attempt, external)
        self.assertIn("records/load.jsonl", [f.replace("\\", "/") for f in files])
        self.assertTrue(any("window-0000.log" in f for f in files))


class DriftTest(unittest.TestCase):
    """P1-3：manifest 取实际部署值，声明值只用于核对漂移。"""

    def _record(self, manifest, label="B0"):
        return {"label": label, "manifest": manifest}

    def _manifest(self, **overrides):
        values = {
            "experiment_id": "E01-B0", "mode": "fixed", "version": "v1.6.3",
            "image_digest": "sha256:" + "a" * 64, "params_sha256": "b" * 64,
            "manifest_sha256": "c" * 64, "load_params": {"plan": "p"},
            "node_budget": {"workers": 2}, "load_location": "pod/x",
            "files": ["manifest.json"],
        }
        values.update(overrides)
        return manifest_module.build(**values)

    def test_no_drift_when_values_match(self):
        matrix = {"conditions": {"version": "v1.6.3",
                                 "imageDigest": "sha256:" + "a" * 64,
                                 "loadLocation": "pod/x"}}
        self.assertEqual(batch_drift(matrix, [self._record(self._manifest())]), [])

    def test_drift_reported_with_label_and_field(self):
        matrix = {"conditions": {"version": "v1.6.3",
                                 "imageDigest": "sha256:" + "f" * 64,
                                 "loadLocation": "pod/x"}}
        problems = batch_drift(matrix, [self._record(self._manifest())])
        self.assertTrue(problems)
        self.assertIn("B0", problems[0])
        self.assertIn("imageDigest", problems[0])


def batch_drift(matrix, records):
    """调用 __main__ 里的漂移检测（私有函数，测试内直接引用）。"""
    from experiments.__main__ import _detect_drift
    return _detect_drift(matrix, records)


class P0ReviewTest(unittest.TestCase):
    """A 复验标记的 3 项 P0 回归测试；全部离线。"""

    # ---- P0-1: experiments run 归档崩溃（Mapping 未导入）

    def test_actual_budget_does_not_raise_name_error(self):
        """_actual_budget 用 isinstance(..., Mapping)，模块必须导入 Mapping。"""
        from experiments.__main__ import _actual_budget
        # 之前这里会抛 NameError: name 'Mapping' is not defined
        result = _actual_budget({"budget": {"nodes": []}}, {})
        self.assertIsInstance(result, dict)
        fallback = _actual_budget({}, {"nodeBudget": {"workers": 2}})
        self.assertEqual(fallback["source"], "matrix-declared")

    def test_full_entry_smoke_writes_runs_and_manifest(self):
        """覆盖完整入口：一组 smoke 跑通，退出码 0，清单文件可打开。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            matrix_path = root / "matrix.json"
            matrix_path.write_text(json.dumps({
                "experimentId": "SMOKE01",
                "conditions": {"version": "v1.6.3",
                               "imageDigest": "sha256:" + "a" * 64,
                               "loadLocation": "pod/checkout"},
                "runs": [{"label": "B0", "mode": "fixed",
                          "paramsSha256": "b" * 64, "manifestSha256": "c" * 64,
                          "plan": "plans/smoke.json"}],
            }), encoding="utf-8")
            output = root / "out"

            def fake_invoke(argv, *, timeout, cwd=None, stop_event=None):
                if argv[:1] == ("deploy",):
                    return {"ok": True, "argv": list(argv), "exitCode": 0,
                            "stdout": {"ok": True, "version": "v1.6.3",
                                       "digest": "sha256:" + "a" * 64,
                                       "paramsSha256": "b" * 64,
                                       "manifestSha256": "c" * 64,
                                       "loadLocation": "pod/checkout",
                                       "budget": {"observedAt": "t",
                                                  "nodeResources": [
                                                      {"allocatableCpuMilli": "1800.000",
                                                       "allocatableMemoryBytes": "1000"}],
                                                  "businessQuota": {"cpu": "3"},
                                                  "controlReserved": {"cpu": "200m"}}}}
                if argv[:2] == ("load", "run"):
                    return {"ok": True, "argv": list(argv), "exitCode": 0,
                            "stdout": {"ok": True, "summary": {
                                "stoppedEarly": False, "windowsPlanned": 1,
                                "windowsWritten": 1,
                                "verification": {"consistent": True,
                                                 "validWindows": 1,
                                                 "problems": []}}}}
                return {"ok": False, "error": {"code": "unexpected"}}

            original_invoke = batch.invoke_cli
            original_start = batch._start_observe
            original_wait = batch._wait_observe_baseline
            original_stop = batch._stop_observe
            original_check = batch._check_observe_coverage
            batch.invoke_cli = fake_invoke
            batch._start_observe = lambda *a, **k: object()
            batch._wait_observe_baseline = lambda *a, **k: None
            batch._stop_observe = lambda *a, **k: {"ok": True, "exitCode": 0}
            batch._check_observe_coverage = lambda *a, **k: None
            try:
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    code = main(["run", "--matrix", str(matrix_path),
                                 "--output-dir", str(output)])
            finally:
                batch.invoke_cli = original_invoke
                batch._start_observe = original_start
                batch._wait_observe_baseline = original_wait
                batch._stop_observe = original_stop
                batch._check_observe_coverage = original_check

            self.assertEqual(code, 0, out.getvalue())
            self.assertTrue((output / "runs.json").is_file())
            manifest_path = output / "B0" / "attempt-1" / "manifest.json"
            self.assertTrue(manifest_path.is_file())
            written = json.loads(manifest_path.read_text(encoding="utf-8"))
            for name in written["files"]:
                self.assertTrue(
                    (output / "B0" / "attempt-1" / name).is_file(),
                    f"manifest.files 里的 {name} 无法打开")

    # ---- P0-2: 只比较稳定的预算条件

    def _budget_manifest(self, label, budget):
        return manifest_module.build(
            experiment_id=label, mode="fixed", version="v1.6.3",
            image_digest="sha256:" + "a" * 64, params_sha256="b" * 64,
            manifest_sha256="c" * 64, load_params={"plan": "smoke"},
            node_budget=budget, load_location="pod/x",
            files=["manifest.json"])

    def test_budget_observed_at_difference_passes(self):
        """B0/B1 预算只差 observedAt 与实时用量时必须通过。"""
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"},
                "observedAt": "2026-01-01T00:00:00Z"}
        later = dict(base, observedAt="2026-01-01T00:00:01Z")
        manifest_module.validate([self._budget_manifest("B0", base),
                                  self._budget_manifest("B1", later)])

    def test_budget_pod_uid_and_usage_difference_passes(self):
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"},
                "categories": {"targets": [{"uid": "uid-a", "cpuMilli": "10"}]}}
        other = dict(base, categories={"targets": [{"uid": "uid-b", "cpuMilli": "99"}]})
        manifest_module.validate([self._budget_manifest("B0", base),
                                  self._budget_manifest("B1", other)])

    def test_budget_quota_change_fails_with_group_and_field(self):
        base = {"nodeCount": 3, "allocatableCpuMilli": 1800.0,
                "allocatableMemoryBytes": 1000, "businessQuota": {"cpu": "3"},
                "controlReserved": {"cpu": "200m"}}
        changed = dict(base, businessQuota={"cpu": "5"})
        with self.assertRaises(manifest_module.ManifestError) as caught:
            manifest_module.validate([self._budget_manifest("B0", base),
                                      self._budget_manifest("B1", changed)])
        message = str(caught.exception)
        self.assertIn("nodeBudget.businessQuota", message)
        self.assertIn("B1", message)

    # ---- P0-3: 观测缺失时禁止报告采集成功

    def test_observe_exit_before_baseline_blocks_load(self):
        """观测在基线阶段失败时不得发压。"""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            records = root / "records"
            records.mkdir()
            process = Mock()
            process.poll.return_value = 1
            process.stderr = io.StringIO("baseline_failed: read timeout")
            problem = batch._wait_observe_baseline(records, process, timeout=0.2)
        self.assertIsNotNone(problem)
        self.assertIn("baseline", problem)

    def test_observe_timeout_without_window_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            process = Mock()
            process.poll.return_value = None
            problem = batch._wait_observe_baseline(Path(directory), process,
                                                   timeout=0.2)
        self.assertIsNotNone(problem)
        self.assertIn("no cluster window", problem)

    def test_baseline_present_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            records = Path(directory)
            (records / "cluster.jsonl").write_text(json.dumps({
                "record": "cluster", "kind": "service", "service": "carts",
                "window": {"start": "a", "end": "b", "valid": True}}) + "\n",
                encoding="utf-8")
            process = Mock()
            process.poll.return_value = None
            self.assertIsNone(
                batch._wait_observe_baseline(records, process, timeout=1.0))

    def test_missing_budget_kind_fails_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            records = Path(directory)
            (records / "cluster.jsonl").write_text(json.dumps({
                "record": "cluster", "kind": "service", "service": "carts",
                "window": {"start": "a", "end": "b", "valid": True}}) + "\n",
                encoding="utf-8")
            problem = batch._check_observe_coverage(records,
                                                    {"windowsWritten": 8})
        self.assertIsNotNone(problem)
        self.assertIn("budget", problem)

    def test_no_cluster_jsonl_fails_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            problem = batch._check_observe_coverage(Path(directory),
                                                    {"windowsWritten": 8})
        self.assertIsNotNone(problem)

    def test_complete_coverage_without_scaling_passes(self):
        """采样完整但没有伸缩事件应通过（负载不足以扩容是正常的）。"""
        with tempfile.TemporaryDirectory() as directory:
            records = Path(directory)
            rows = [
                {"record": "cluster", "kind": "service", "service": "carts",
                 "window": {"start": "a", "end": "b", "valid": True}},
                {"record": "cluster", "kind": "budget",
                 "window": {"start": "a", "end": "b", "valid": True}},
            ]
            (records / "cluster.jsonl").write_text(
                "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            self.assertIsNone(batch._check_observe_coverage(
                records, {"windowsWritten": 8}))


if __name__ == "__main__":
    unittest.main()
