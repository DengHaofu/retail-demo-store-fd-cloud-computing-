"""离线验证压测计划解析、窗口划分、逐秒请求量分配和记录核验。"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from lib.kubernetes import KubernetesError
from lib.storage import append_jsonl

from . import load


def _plan(**overrides):
    base = {
        "name": "t",
        "windowSeconds": 15,
        "phases": [
            {"name": "baseline", "rps": 1, "durationSeconds": 30},
            {"name": "ramp", "fromRps": 1, "toRps": 3, "durationSeconds": 30},
        ],
    }
    base.update(overrides)
    return base


class ParsePlanTest(unittest.TestCase):
    def test_defaults_and_flat_phase(self):
        plan = load._parse_plan(_plan())
        self.assertEqual(plan["mix"], {"browse": 70.0, "cart": 20.0, "checkout": 10.0})
        self.assertEqual(plan["phases"][0]["fromRps"], 1.0)
        self.assertEqual(plan["phases"][0]["toRps"], 1.0)

    def test_rejects_empty_phases(self):
        with self.assertRaises(load.PlanError):
            load._parse_plan({"phases": []})

    def test_rejects_phase_without_rate(self):
        with self.assertRaises(load.PlanError):
            load._parse_plan(_plan(phases=[{"name": "x", "durationSeconds": 10}]))

    def test_rejects_negative_rate(self):
        with self.assertRaises(load.PlanError):
            load._parse_plan(_plan(phases=[{"name": "x", "rps": -1, "durationSeconds": 10}]))

    def test_rejects_mix_missing_kind(self):
        with self.assertRaises(load.PlanError):
            load._parse_plan(_plan(mix={"browse": 100}))


class WindowsTest(unittest.TestCase):
    def test_window_split_and_target_arrivals(self):
        plan = load._parse_plan(_plan())
        result = load._windows(plan)
        self.assertEqual(len(result), 4)
        self.assertEqual(result[0]["phase"], "baseline")
        self.assertAlmostEqual(result[0]["targetArrivals"], 15.0)
        # 请求速率在 30 秒内从 1 次/秒升至 3 次/秒，平均每秒 2 次，共 60 次。
        total = sum(w["targetArrivals"] for w in result if w["phase"] == "ramp")
        self.assertAlmostEqual(total, 60.0)

    def test_rates_per_second_sum_matches_target(self):
        plan = load._parse_plan(_plan())
        for window in load._windows(plan):
            rates = load._rates_per_second(window)
            self.assertEqual(len(rates), 15)
            self.assertEqual(sum(rates), round(window["targetArrivals"]))

    def test_zero_rate_window(self):
        plan = load._parse_plan(_plan(phases=[{"name": "idle", "rps": 0, "durationSeconds": 15}]))
        (window,) = load._windows(plan)
        self.assertEqual(load._rates_per_second(window), [0] * 15)


class VerifyTest(unittest.TestCase):
    def _window(self, index, issued, results, unissued=0, valid=True, phase="p",
                completed=None):
        # completed 只统计收到响应的请求，默认取 success、http4xx 和 http5xx 之和。
        if completed is None:
            completed = sum(int(results.get(key, 0))
                            for key in ("success", "http4xx", "http5xx"))
        return {
            "record": "load", "windowIndex": index, "phase": phase,
            "window": {"valid": valid, "reason": None if valid else "x",
                       "start": "t", "end": "t2", "seconds": 15},
            "targetArrivals": issued + unissued,
            "issued": issued, "completed": completed, "unissued": unissued,
            "results": results, "ordersCreated": 1, "latencyMs": {},
        }

    def test_consistent_records_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = Path(tmp)
            results = {"success": 8, "http4xx": 1, "http5xx": 1, "timeout": 2, "connectError": 0}
            append_jsonl(records / "load.jsonl", self._window(0, 12, results))
            outcome = load._verify_records(records_dir=records, executed=1)
            self.assertTrue(outcome["consistent"])
            self.assertEqual(outcome["totals"]["success"], 8)
            self.assertEqual(outcome["totals"]["completed"], 10)
            self.assertEqual(outcome["totals"]["ordersCreated"], 1)

    def test_mismatch_is_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = Path(tmp)
            results = {"success": 5, "http4xx": 0, "http5xx": 0, "timeout": 0, "connectError": 0}
            append_jsonl(records / "load.jsonl", self._window(0, 10, results))
            outcome = load._verify_records(records_dir=records, executed=1)
            self.assertFalse(outcome["consistent"])
            self.assertTrue(any("classified" in p for p in outcome["problems"]))

    def test_completed_mismatch_is_reported(self):
        """旧记录把超时请求也计入 completed，核验时应报告计数不一致。"""
        with tempfile.TemporaryDirectory() as tmp:
            records = Path(tmp)
            results = {"success": 8, "http4xx": 1, "http5xx": 1, "timeout": 2, "connectError": 0}
            append_jsonl(records / "load.jsonl", self._window(0, 12, results, completed=12))
            outcome = load._verify_records(records_dir=records, executed=1)
            self.assertFalse(outcome["consistent"])
            self.assertTrue(any("responded" in p for p in outcome["problems"]))

    def test_invalid_window_is_listed_not_zeroed(self):
        with tempfile.TemporaryDirectory() as tmp:
            records = Path(tmp)
            append_jsonl(records / "load.jsonl", self._window(0, 0, {}, valid=False))
            outcome = load._verify_records(records_dir=records, executed=1)
            self.assertFalse(outcome["consistent"])
            self.assertEqual(outcome["validWindows"], 0)


class LoadRunTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "plan.json"
        self.path.write_text(json.dumps(_plan()), encoding="utf-8")
        self.script = self.root / "executor.js"
        self.script.write_text("// example", encoding="utf-8")
        self.session = Mock(namespace="retail")
        ready = {"conditions": [{"type": "Ready", "status": "True"}]}
        self.session.cluster.workload_pods.return_value = [
            {"metadata": {"name": "b"}, "status": ready},
            {"metadata": {"name": "a", "deletionTimestamp": "now"}, "status": ready},
        ]

    def test_bad_plan_does_not_create_a_session(self):
        factory = Mock()
        for plan in (_plan(phases=[]), _plan(windowSeconds=False), _plan(maxConcurrency=0),
                     _plan(timeoutMs=-1), _plan(drainSeconds=-1)):
            with self.subTest(plan=plan), self.assertRaises(load.PlanError):
                self.path.write_text(json.dumps(plan), encoding="utf-8")
                load.prepare_load(self.path, executor_script=self.script, session_factory=factory)
        factory.assert_not_called()

    def prepare(self):
        times = iter(datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=i * 15)
                     for i in range(10))
        return load.prepare_load(self.path, executor_script=self.script,
                                 session_factory=lambda: self.session, now=lambda: next(times))

    def test_summary_checks_only_the_executed_prefix_and_counts_actual_records(self):
        self.session.cluster.exec.return_value = json.dumps({
            "issued": 1, "completed": 1, "targetArrivals": 1, "unissued": 0, "ordersCreated": 0,
            "results": {**dict.fromkeys(load.RESULT_KINDS, 0), "success": 1}, "latencyMs": {},
        })
        for executed, indices, expected in (
            (4, [0, 1, 2, 3], True), (4, [0, 1, 3], False), (4, [0, 1, 1, 3], False),
            (4, [0, 2, 1, 3], False), (4, [], False), (2, [0, 1], True), (2, [0, 2], False),
            (2, [0, 1, 2], False), (2, [0, True], False), (0, [], True),
        ):
            with self.subTest(executed=executed, indices=indices), tempfile.TemporaryDirectory() as tmp:
                job = self.prepare()
                rows = [job.run_next().record for _ in range(executed)]
                for index in indices:
                    row = rows[index] if index < executed else rows[-1]
                    append_jsonl(Path(tmp) / "load.jsonl", {**row, "windowIndex": index})
                report = job.summarize(Path(tmp))
                verification = report["verification"]
                self.assertEqual(report["windowsPlanned"], 4)
                self.assertEqual(report["stoppedEarly"], executed < 4)
                self.assertEqual(report["windowsWritten"], len(indices))
                self.assertEqual(verification["windows"], len(indices))
                self.assertEqual(verification["consistent"], expected)
                self.assertEqual(bool(verification["problems"]), not expected)

    def test_invalid_target_never_breaks_summary(self):
        job = self.prepare()
        counts = {"issued": 0, "completed": 0, "unissued": 0, "ordersCreated": 0,
                  "results": dict.fromkeys(load.RESULT_KINDS, 0), "latencyMs": {}}
        for target in (None, "unknown", -1, float("inf")):
            with self.subTest(target=target):
                text = json.dumps({**counts, "targetArrivals": target})
                self.session.cluster.exec.return_value = text
                result = job.run_next()
                self.assertEqual(result.raw, text)
                self.assertFalse(result.record["window"]["valid"])
                self.assertIn("targetArrivals", result.record["window"]["reason"])
                append_jsonl(self.root / "load.jsonl", result.record)
        report = job.summarize(self.root)
        self.assertEqual(report["verification"]["validWindows"], 0)
        self.assertFalse(report["verification"]["consistent"])

    def test_failed_executor_keeps_both_streams_and_short_window_reason(self):
        job = self.prepare()
        self.session.cluster.exec.side_effect = KubernetesError(
            "kubectl failed", stdout="partial stdout", stderr="full stderr",
        )
        result = job.run_next()
        self.assertFalse(result.record["window"]["valid"])
        self.assertEqual(result.record["window"]["reason"], "executor failed: kubectl failed")
        self.assertEqual(result.raw, "partial stdout\nfull stderr")

    def test_run_executes_in_order_retains_failures_and_checks_written_rows(self):
        job = self.prepare()
        execute = self.session.cluster.exec
        execute.assert_not_called()
        self.assertEqual(job.executor, "pod/b")
        good = json.dumps({
            "results": {"success": 12, "timeout": 3, "http4xx": 0, "http5xx": 0, "connectError": 0},
            "issued": 15, "completed": 12, "targetArrivals": 15, "unissued": 0,
            "ordersCreated": 4, "latencyMs": {},
        })
        execute.side_effect = [good, RuntimeError("timeout"), "not JSON", good]
        results = [job.run_next() for _ in range(4)]
        self.assertIsNone(job.run_next())
        self.assertEqual(execute.call_count, 4)
        self.assertEqual([w.record["phaseStart"] for w in results], [True, False, True, False])
        self.assertEqual([w.raw for w in results], [good, "timeout", "not JSON", good])
        self.assertEqual(results[0].record["issuedRate"], 1)
        self.assertIn("executor failed", results[1].record["window"]["reason"])
        self.assertIn("bad executor output", results[2].record["window"]["reason"])
        self.assertFalse((self.root / "load.jsonl").exists())
        for result in results:
            append_jsonl(self.root / "load.jsonl", result.record)
        report = job.summarize(self.root)
        self.assertFalse(report["stoppedEarly"])
        self.assertEqual(report["verification"]["validWindows"], 2)
        self.assertFalse(report["verification"]["consistent"])
        self.assertFalse((self.root / "load-summary.json").exists())
        self.session.cluster.workload_pods.assert_called_once()
