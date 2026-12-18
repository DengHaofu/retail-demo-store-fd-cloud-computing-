"""controller 的离线测试：用假端口驱动一轮协调；不访问集群。"""
from datetime import datetime, timezone
import io
import json
import threading
import unittest

from autoscaler import api
from autoscaler.adapters import KubeView, ScaleExecutor, StdoutRecorder
from autoscaler.controller import CapacityController
from autoscaler.core import parse_policy
from autoscaler.ports import Observation

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
POLICY = {
    "tolerance": 0.1, "staleSeconds": 45,
    "scaleUp": {"maxStep": 2}, "scaleDown": {"maxStep": 1, "stabilizationSeconds": 60},
    "services": [
        {"name": "catalog", "minReplicas": 1, "maxReplicas": 4, "qpsPerPod": 50, "cpuTargetUtilization": 0.6},
        {"name": "carts", "minReplicas": 1, "maxReplicas": 4, "qpsPerPod": 30, "cpuTargetUtilization": 0.6},
    ],
}


def sig(value):
    return {"value": value, "valid": True, "at": NOW.isoformat(), "windowSeconds": 15}


class FakeMetrics:
    def __init__(self, qps=(120, 10), fail=False):
        self.qps, self.fail = qps, fail

    def read(self, targets, *, at):
        if self.fail:
            raise RuntimeError("metrics boom")
        return {"catalog": {"qps": sig(self.qps[0]), "cpu": sig(10)},
                "carts": {"qps": sig(self.qps[1]), "cpu": sig(10)}}


class FakeResources:
    def __init__(self, fail=False):
        self.fail = fail

    def read(self):
        if self.fail:
            raise RuntimeError("api down")
        pod = {"desired": 1, "created": 1, "scheduled": 1, "ready": 1, "terminating": 0,
               "podCpuMilli": 256, "podMemoryMi": 256}
        resources = {
            "observedAt": NOW.isoformat(), "services": {"catalog": dict(pod), "carts": dict(pod)},
            "nodes": [{"name": "w1", "freeCpuMilli": 2000, "freeMemoryMi": 4000,
                       "targetCpuMilli": 512, "targetMemoryMi": 512}],
            "quota": None, "pending": [],
        }
        return Observation(resources, {"catalog": (), "carts": ()})


class FakeExecutor:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    def apply(self, targets, *, should_stop=None):
        self.calls.append(dict(targets))
        if self.fail:
            raise RuntimeError("forbidden")
        return {name: {"status": "accepted", "requested": value} for name, value in targets.items()}


class ListRecorder:
    def __init__(self):
        self.records = []

    def append(self, record):
        self.records.append(record)


def build(metrics=None, resources=None, executor=None, recorder=None, **config):
    return CapacityController(metrics=metrics or FakeMetrics(), resources=resources or FakeResources(),
                              executor=executor or FakeExecutor(), recorder=recorder or ListRecorder(),
                              policy=parse_policy(POLICY), interval_seconds=config.get("intervalSeconds", 15),
                              dry_run=config.get("dryRun", False),
                              clock=lambda: NOW)


class ReconcileTest(unittest.TestCase):
    def test_scale_up_is_executed_and_recorded_per_service(self):
        executor, recorder = FakeExecutor(), ListRecorder()
        summary = build(executor=executor, recorder=recorder).reconcile(now=NOW)
        self.assertTrue(summary["ok"])
        self.assertEqual(executor.calls, [{"catalog": 3}])
        self.assertEqual([r["service"] for r in recorder.records], ["catalog", "carts"])
        catalog = recorder.records[0]
        self.assertEqual(catalog["ts"], NOW.isoformat())
        self.assertEqual(catalog["execution"]["status"], "accepted")
        self.assertEqual(catalog["ready"], 1)  # ready is reported separately from the target
        self.assertEqual(recorder.records[1]["execution"]["status"], "no-change")

    def test_no_write_after_stop(self):
        executor, recorder = FakeExecutor(), ListRecorder()
        stop = threading.Event()
        stop.set()
        build(executor=executor, recorder=recorder).reconcile(now=NOW, stop_event=stop)
        self.assertEqual(executor.calls, [])
        self.assertEqual(recorder.records[0]["execution"]["status"], "skipped")

    def test_dry_run_never_writes(self):
        executor, recorder = FakeExecutor(), ListRecorder()
        build(executor=executor, recorder=recorder, dryRun=True).reconcile(now=NOW)
        self.assertEqual(executor.calls, [])
        self.assertEqual(recorder.records[0]["execution"]["status"], "dry-run")

    def test_metrics_failure_holds(self):
        executor = FakeExecutor()
        summary = build(metrics=FakeMetrics(fail=True), executor=executor).reconcile(now=NOW)
        self.assertTrue(summary["ok"])
        self.assertEqual(executor.calls, [])
        self.assertIn("metrics unavailable", " ".join(summary["services"]["catalog"]["reasons"]))

    def test_resource_failure_skips_cycle_without_writing(self):
        executor, recorder = FakeExecutor(), ListRecorder()
        summary = build(resources=FakeResources(fail=True), executor=executor, recorder=recorder).reconcile(now=NOW)
        self.assertFalse(summary["ok"])
        self.assertEqual(executor.calls, [])
        self.assertEqual({r["kind"] for r in recorder.records}, {"cycle-error"})

    def test_incomplete_snapshot_fails_decision_without_updating_history(self):
        class MissingService(FakeResources):
            def read(self):
                observation = super().read()
                del observation.resources["services"]["carts"]
                return observation

        recorder, executor = ListRecorder(), FakeExecutor()
        controller = build(resources=MissingService(), recorder=recorder, executor=executor)
        result = controller.reconcile(now=NOW)
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "decide")
        self.assertFalse(controller.history)
        self.assertFalse(executor.calls)
        self.assertEqual([(row["service"], row["stage"]) for row in recorder.records],
                         [("catalog", "decide"), ("carts", "decide")])

    def test_executor_failure_is_recorded_not_raised(self):
        recorder = ListRecorder()
        build(executor=FakeExecutor(fail=True), recorder=recorder).reconcile(now=NOW)
        self.assertEqual(recorder.records[0]["execution"]["status"], "failed")

    def test_history_carries_between_cycles(self):
        controller = build()
        controller.reconcile(now=NOW)
        self.assertIn("catalog", controller.history)
        self.assertEqual(controller.cycle, 1)

    def test_run_loop_stops(self):
        stop = threading.Event()
        cycles = []
        controller = build(intervalSeconds=0.01)
        controller.on_cycle = lambda summary: (cycles.append(summary), len(cycles) >= 3 and stop.set())
        thread = threading.Thread(target=controller.run, kwargs={"stop_event": stop})
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertGreaterEqual(len(cycles), 3)


class ObserveCompatibilityTest(unittest.TestCase):
    """验证观测模块能将控制器输出的 JSONL 日志转换为决策事件。"""

    def test_lines_parse_into_decision_events(self):
        from cli.services.shared.events import controller_decisions

        class WindowMetrics(FakeMetrics):
            def read(self, targets, *, at):
                samples = super().read(targets, at=at)
                samples["catalog"]["cpu"]["windowSeconds"] = 12.5
                samples["carts"]["qps"].update(valid=False, reason="counter reset", windowSeconds=17)
                del samples["carts"]["cpu"]
                return samples

        stream = io.StringIO()
        build(metrics=WindowMetrics(), recorder=StdoutRecorder(stream)).reconcile(now=NOW)
        events = controller_decisions(stream.getvalue(), seen=set())
        self.assertEqual([e["service"] for e in events], ["catalog", "carts"])
        self.assertTrue(all(e["category"] == "decision" and e["source"] == "autoscaler" for e in events))
        self.assertEqual(events[0]["decision"]["final"], 3)
        raw = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual([event["decision"] for event in events], raw)
        catalog, carts = (event["decision"]["signals"] for event in events)
        self.assertEqual(catalog["qps"]["windowSeconds"], 15)
        self.assertEqual(catalog["cpu"]["windowSeconds"], 12.5)
        self.assertFalse(carts["qps"]["valid"])
        self.assertEqual(carts["qps"]["windowSeconds"], 17)
        self.assertIsNone(carts["cpu"]["windowSeconds"])


# --------------------------------------------------------------------------- P1 regression tests (#11 review)


class ScriptedExecutor:
    """Returns a fixed per-service outcome; services missing from `outcomes` get no result."""

    def __init__(self, outcomes):
        self.calls, self.outcomes = [], outcomes

    def apply(self, targets, *, should_stop=None):
        self.calls.append(dict(targets))
        return {name: dict(self.outcomes[name]) for name in targets if name in self.outcomes}


class SnapshotResources:
    """Resource view with configurable replicas and an optional namespace quota."""

    def __init__(self, desired=(1, 1), quota=None):
        self.desired, self.quota = desired, quota

    def read(self):
        def pod(n):
            return {"desired": n, "created": n, "scheduled": n, "ready": n, "terminating": 0,
                    "podCpuMilli": 256, "podMemoryMi": 256}
        used = 256 * sum(self.desired)
        resources = {
            "observedAt": NOW.isoformat(),
            "services": {"catalog": pod(self.desired[0]), "carts": pod(self.desired[1])},
            "nodes": [{"name": "w1", "freeCpuMilli": 4000, "freeMemoryMi": 8000,
                       "targetCpuMilli": used, "targetMemoryMi": used}],
            "quota": self.quota, "pending": [],
        }
        return Observation(resources, {"catalog": (), "carts": ()})


class StaleMetrics:
    def read(self, targets, *, at):
        old = "2026-12-13T11:50:00+00:00"  # 10 minutes before NOW, staleSeconds is 45
        stale = {"value": 1, "valid": True, "at": old, "windowSeconds": 15}
        return {name: {"qps": dict(stale), "cpu": dict(stale)} for name in targets}


class WriteFailureTest(unittest.TestCase):
    """A failed replica write is not a successful cycle and must not refresh lastSuccessAt."""

    BOTH_UP = (120, 90)  # catalog -> 3, carts -> 3

    def run_with(self, executor, board):
        controller = build(metrics=FakeMetrics(qps=self.BOTH_UP), executor=executor)
        controller.on_cycle = board.update
        return controller.reconcile(now=NOW)

    def test_total_failure_is_not_success(self):
        board = api.StatusBoard()
        board.mark_config("abc")
        summary = self.run_with(FakeExecutor(fail=True), board)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["stage"], "execute")
        self.assertEqual(summary["failedServices"], ["carts", "catalog"])
        self.assertIsNone(board.snapshot()["lastSuccessAt"])
        self.assertEqual(api.readyz(board)[0], 503)
        self.assertEqual(board.snapshot()["writeFailuresTotal"], 2)

    def test_partial_failure_is_not_success(self):
        board = api.StatusBoard()
        board.mark_config("abc")
        executor = ScriptedExecutor({"catalog": {"status": "accepted"},
                                     "carts": {"status": "failed", "error": "conflict"}})
        summary = self.run_with(executor, board)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["failedServices"], ["carts"])
        self.assertEqual(summary["execution"]["catalog"]["status"], "accepted")
        state = board.snapshot()
        self.assertIsNone(state["lastSuccessAt"])
        self.assertEqual((state["writesTotal"], state["writeFailuresTotal"]), (1, 1))

    def test_missing_executor_result_counts_as_failed(self):
        executor = ScriptedExecutor({"catalog": {"status": "accepted"}})
        summary = build(metrics=FakeMetrics(qps=self.BOTH_UP), executor=executor).reconcile(now=NOW)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["execution"]["carts"]["status"], "failed")

    def test_failure_after_success_keeps_old_last_success_and_drops_readiness(self):
        board = api.StatusBoard()
        board.mark_config("abc")
        board.update({"ts": "2026-12-13T11:59:45+00:00", "ok": True})
        self.assertEqual(api.readyz(board)[0], 200)
        self.run_with(FakeExecutor(fail=True), board)
        self.assertEqual(board.snapshot()["lastSuccessAt"], "2026-12-13T11:59:45+00:00")
        code, payload = api.readyz(board)
        self.assertEqual(code, 503)
        self.assertIn("execute", payload["reason"])
        self.run_with(FakeExecutor(), board)  # recovery: a fully successful cycle
        self.assertEqual(board.snapshot()["lastSuccessAt"], NOW.isoformat())
        self.assertEqual(api.readyz(board)[0], 200)


class StopDuringCycleTest(unittest.TestCase):
    def test_stop_during_first_patch_skips_second_without_recording_success(self):
        stop = threading.Event()
        calls = []

        def request(path, method, body):
            calls.append((method, path.split("/")[-2]))
            stop.set()  # 第一条请求尚未返回时收到停止信号。
            return body

        executor = ScaleExecutor(KubeView(request, "test"), ["catalog", "carts"])
        board = api.StatusBoard()
        board.mark_config("abc")
        controller = build(metrics=FakeMetrics(qps=(120, 90)), executor=executor)
        controller.on_cycle = board.update
        summary = controller.reconcile(now=NOW, stop_event=stop)

        self.assertEqual(calls, [("PATCH", "carts")])
        self.assertEqual(summary["execution"]["carts"]["status"], "accepted")
        self.assertEqual(summary["execution"]["catalog"], {"status": "skipped", "reason": "stopping"})
        self.assertFalse(summary["ok"])
        self.assertIsNone(board.snapshot()["lastSuccessAt"])
        self.assertEqual(board.snapshot()["writesTotal"], 1)
        self.assertEqual(board.snapshot()["writeFailuresTotal"], 0)

    def test_sigterm_during_observe_prevents_the_write(self):
        stop, executor = threading.Event(), FakeExecutor()

        class StoppingMetrics(FakeMetrics):
            def read(self, targets, *, at):
                stop.set()  # SIGTERM arrives while the cycle is reading metrics
                return super().read(targets, at=at)

        summary = build(metrics=StoppingMetrics(), executor=executor).reconcile(now=NOW, stop_event=stop)
        self.assertEqual(executor.calls, [])
        self.assertEqual(summary["execution"]["catalog"]["status"], "skipped")

    def test_run_loop_never_writes_after_stop(self):
        stop, executor = threading.Event(), FakeExecutor()
        controller = build(executor=executor, intervalSeconds=0.01)
        controller.on_cycle = lambda summary: stop.set()
        controller.run(stop_event=stop)
        self.assertEqual(len(executor.calls), 1)  # only the cycle that started before the stop


class AbnormalMetricsTest(unittest.TestCase):
    def test_stale_metrics_never_scale_down(self):
        executor = FakeExecutor()
        summary = build(metrics=StaleMetrics(), resources=SnapshotResources(desired=(3, 3)),
                        executor=executor).reconcile(now=NOW)
        self.assertEqual(executor.calls, [])
        self.assertEqual(summary["services"]["catalog"]["final"], 3)
        self.assertIn("stale", json.dumps(summary["services"]["catalog"]["signals"]))

    def test_metrics_read_failure_never_scales_down(self):
        executor = FakeExecutor()
        build(metrics=FakeMetrics(fail=True), resources=SnapshotResources(desired=(3, 3)),
              executor=executor).reconcile(now=NOW)
        self.assertEqual(executor.calls, [])


class SharedBudgetTest(unittest.TestCase):
    QUOTA = {"hardCpuMilli": 1280, "hardMemoryMi": 10000, "usedCpuMilli": 512, "usedMemoryMi": 512,
             "targetUsedCpuMilli": 512, "targetUsedMemoryMi": 512}  # room for 5 target pods in total

    def test_two_services_split_a_short_budget_deterministically(self):
        outcomes = []
        for _ in range(2):  # same inputs -> same split
            executor, recorder = FakeExecutor(), ListRecorder()
            summary = build(metrics=FakeMetrics(qps=(200, 120)), resources=SnapshotResources(quota=self.QUOTA),
                            executor=executor, recorder=recorder).reconcile(now=NOW)
            outcomes.append((executor.calls, summary["budget"]["fairShare"]))
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["budget"]["conflict"])
            self.assertEqual(summary["budget"]["want"], {"catalog": 4, "carts": 4})
            self.assertTrue(all(r["budgetConflict"] for r in recorder.records))
            carts = summary["services"]["carts"]["budget"]
            self.assertEqual((carts["unmetReplicas"], carts["limitedBy"]), (2, "quota-cpu"))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0], ([{"catalog": 3, "carts": 2}], {"catalog": 3, "carts": 2}))


if __name__ == "__main__":
    unittest.main()
