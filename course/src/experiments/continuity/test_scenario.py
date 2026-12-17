"""continuity/scenario 的离线测试；不访问集群、不起子进程。"""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

from experiments.__main__ import main
from experiments.continuity import ContinuityError, scenario
from lib.storage import append_jsonl, iter_jsonl


class ScenarioValidationTest(unittest.TestCase):
    def _args(self, directory, **overrides):
        values = {
            "experiment_id": "T04", "service": "carts",
            "base_replicas": 1, "up_replicas": 2,
            "plan": "cli/commands/load/plans/smoke.json",
            "records_dir": Path(directory) / "records",
        }
        values.update(overrides)
        return values

    def test_rejects_replica_bounds(self):
        with tempfile.TemporaryDirectory() as directory:
            for base, up in ((0, 2), (2, 2), (2, 1)):
                with self.subTest(base=base, up=up):
                    with self.assertRaises(ContinuityError):
                        scenario.run_scenario(
                            **self._args(directory, base_replicas=base, up_replicas=up))

    def test_rejects_window_order(self):
        with tempfile.TemporaryDirectory() as directory:
            for up_at, down_at in ((0, 10), (10, 10), (20, 10)):
                with self.subTest(up_at=up_at, down_at=down_at):
                    with self.assertRaises(ContinuityError):
                        scenario.run_scenario(
                            **self._args(directory, up_at=up_at, down_at=down_at))

    def test_refuses_non_empty_records_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            records = Path(directory) / "records"
            records.mkdir()
            (records / "old.jsonl").write_text("{}\n", encoding="utf-8")
            with self.assertRaises(ContinuityError):
                scenario.run_scenario(**self._args(directory))


class ScenarioCaptureTest(unittest.TestCase):
    """走命令入口，只有 CLI 子进程使用替身。"""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.records = Path(temp.name) / "records"
        self.observer = MagicMock()
        self.observer.poll.return_value = None
        self.observer.wait.return_value = 1
        self.scaled_down = Event()
        self.summary = {"windowsPlanned": 2, "windowsWritten": 2, "stoppedEarly": False,
                        "verification": {"consistent": True, "validWindows": 2}}
        self.mode = "normal"

    def cli(self, command, **kwargs):
        if command[4] == "status":
            ready = 0 if self.mode == "not-ready" else 1
            payload = {"mode": "fixed", "controller": {"actual": 0},
                       "replicas": {"carts": {"desired": 1, "actual": 1, "ready": ready}}}
        else:
            self.assertEqual(command[4], "scale")
            replicas = int(command[-1])
            trigger = {"from": 3 - replicas, "to": replicas, "service": "carts",
                       "at": "2026-01-01T00:00:12Z" if replicas == 2 else "2026-01-01T00:00:22Z"}
            payload = {**trigger, "trigger": trigger, "ready": replicas, "pods": []}
            if replicas == 1:
                self.scaled_down.set()
        return subprocess.CompletedProcess(command, 0, json.dumps({"ok": True, **payload}), "")

    def tick(self, start, *, baseline=False):
        bounds = {"start": f"2026-01-01T00:00:{start:02d}Z",
                  "end": f"2026-01-01T00:00:{start + 10:02d}Z", "valid": not baseline}
        for name in ("catalog", "carts", "budget"):
            row = {"record": "cluster", "window": dict(bounds), "kind": "budget"}
            if name != "budget":
                row.update(kind="service", service=name, target=True, pods=[{"uid": name}])
            if start == 10 and name == "carts":
                if self.mode == "no-pods":
                    row["pods"] = []
                if self.mode in ("partial", "invalid"):
                    row["window"].update(valid=False, partial=self.mode == "partial")
            append_jsonl(self.records / "cluster.jsonl", row)
        return bounds

    def start(self, command, **kwargs):
        if command[4] == "observe":
            self.tick(0, baseline=True)
            return self.observer
        self.assertEqual(command[4], "load")
        loader = MagicMock()
        loader.__enter__.return_value = loader
        loader.returncode = 0
        loader.poll.return_value = 0
        loader.communicate.side_effect = self.load
        return loader

    def load(self, timeout):
        if not self.scaled_down.wait(timeout):
            raise subprocess.TimeoutExpired("load", timeout)
        for i, start in enumerate((10, 20)):
            bounds = self.tick(start)
            if self.mode != "missing-load":
                append_jsonl(self.records / "load.jsonl", {
                    "record": "load", "windowIndex": i, "window": bounds})
        return json.dumps({"ok": True, "summary": self.summary}), ""

    def invoke(self, *, fails_with=None):
        output = io.StringIO()
        with patch.object(subprocess, "run", side_effect=self.cli), \
                patch.object(subprocess, "Popen", side_effect=self.start), \
                contextlib.redirect_stdout(output):
            code = main(["continuity-scenario", "--experiment-id", "T04", "--plan", "smoke",
                         "--service", "carts", "--records-dir", str(self.records),
                         "--up-at", "0.005", "--down-at", "0.01", "--timeout", "3"])
        result = json.loads(output.getvalue())
        self.assertEqual(code, 1 if fails_with else 0, result)
        self.assertEqual(result["ok"], not fails_with)
        if fails_with:
            self.assertIn(fails_with, result["error"]["message"])
        self.observer.terminate.assert_called_once()
        return result

    def test_c1_and_c2_are_archived_in_order(self):
        result = self.invoke()
        events = list(iter_jsonl(self.records / "events.jsonl"))
        self.assertEqual([e["to"] for e in events], [2, 1])
        self.assertEqual([e["at"] for e in events],
                         [result["c1"]["triggerAt"], result["c2"]["triggerAt"]])
        self.assertIsNone(result["coverage"])

    def test_stopped_early_fails_and_keeps_records(self):
        self.summary["stoppedEarly"] = True
        self.invoke(fails_with="stopped early")
        self.assertTrue((self.records / "load.jsonl").exists())

    def test_unready_start_blocks_capture(self):
        self.mode = "not-ready"
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(subprocess, "run", side_effect=self.cli), \
                patch.object(subprocess, "Popen") as start:
            with self.assertRaisesRegex(ContinuityError, "starting replicas"):
                scenario.run_scenario(experiment_id="T04", service="carts", base_replicas=1,
                                      up_replicas=2, plan="smoke", records_dir=Path(directory))
            start.assert_not_called()

    def test_missing_windows_fail(self):
        self.summary["windowsPlanned"] = 3
        self.invoke(fails_with="planned")

    def test_inconsistent_verification_fails(self):
        self.summary["verification"]["consistent"] = False
        self.invoke(fails_with="inconsistent")

    def test_partial_verification_cannot_claim_complete_capture(self):
        self.summary["verification"]["validWindows"] = 1
        self.invoke(fails_with="valid load windows")

    def test_summary_alone_cannot_replace_load_records(self):
        self.mode = "missing-load"
        self.invoke(fails_with="load.jsonl")

    def test_failed_observer_shutdown_fails_scenario(self):
        self.observer.terminate.side_effect = OSError("failed to stop observer")
        self.invoke(fails_with="failed to stop observer")
        self.observer.kill.assert_called_once()

    def test_missing_pod_identity_is_not_a_metric_delay(self):
        self.mode = "no-pods"
        self.invoke(fails_with="carts service/pods")

    def test_invalid_target_without_partial_flag_fails(self):
        self.mode = "invalid"
        self.invoke(fails_with="carts service/pods")

    def test_partial_target_metrics_remain_a_diagnostic(self):
        self.mode = "partial"
        result = self.invoke()
        self.assertIn("carts service/pods", result["coverage"])


if __name__ == "__main__":
    unittest.main()
