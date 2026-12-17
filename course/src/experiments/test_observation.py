"""通过矩阵入口验证观测生命周期。只替换子进程，不替换基线、覆盖或归档逻辑。"""
import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock, patch

from experiments import batch, observation
from experiments.__main__ import main
from lib.storage import append_jsonl, read_json, write_json_atomic


def window(start, end, valid=True):
    return {"start": f"2026-01-01T00:00:{start:02d}Z",
            "end": f"2026-01-01T00:00:{end:02d}Z", "valid": valid}


class IntervalTest(unittest.TestCase):
    def test_naive_boundary_cannot_count_as_utc_coverage(self):
        for key in ("start", "end"):
            bounds = window(0, 5)
            bounds[key] = bounds[key].removesuffix("Z")
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "UTC"):
                observation.interval({"window": bounds})


class ObservationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.output = self.root / "out"
        self.records = self.output / "B0/attempt-1/records"
        self.matrix = self.root / "matrix.json"
        self.run_spec = {"label": "B0", "mode": "fixed", "plan": "smoke",
                         "paramsSha256": "a" * 64, "manifestSha256": "b" * 64}
        write_json_atomic(self.matrix, {
            "experimentId": "TEST", "conditions": {"loadLocation": "pod/checkout"},
            "runs": [self.run_spec],
        })
        self.observer = MagicMock()
        self.observer.poll.return_value = None
        self.observer.wait.return_value = 1  # Windows 主动 terminate
        self.loader = MagicMock()
        self.loader.__enter__.return_value = self.loader
        self.loader.returncode = 0
        self.loader.poll.return_value = 0
        self.loader.communicate.side_effect = self.load
        self.mode = "normal"

    def tick(self, start, end, *, first=False):
        for name in ("catalog", "carts", "budget"):
            if name == self.mode and not first:
                continue
            if self.mode == "partial-baseline" and name != "catalog":
                continue
            valid = not first and not (self.mode in ("invalid", "partial") and name == "carts")
            row = {"record": "cluster", "window": window(start, end, valid)}
            if self.mode == "partial" and name == "carts" and not first:
                row["window"]["partial"] = True
            if name == "budget":
                row["kind"] = "budget"
            else:
                pods = [] if self.mode == "pods" and not first else [{"uid": name + "-1"}]
                row.update(kind="service", target=True, service=name, pods=pods)
            append_jsonl(self.records / "cluster.jsonl", row)

    def start(self, command, **kwargs):
        if command[4] == "observe":
            self.tick(0, 3, first=True)
            if self.mode == "baseline-exit":
                self.observer.poll.return_value = 1
            if self.mode == "cancel":
                self.stop.set()
            if self.mode == "interrupt":
                self.observer.poll.side_effect = [KeyboardInterrupt, None]
            return self.observer
        self.assertEqual(command[4], "load")
        return self.loader

    def load(self, timeout):
        if self.mode == "cancel-load":
            self.stop.set()
            self.loader.poll.return_value = None
            raise subprocess.TimeoutExpired("load", timeout)
        if self.mode in ("early", "early-zero"):
            self.observer.poll.return_value = 17 if self.mode == "early" else 0
            self.loader.poll.return_value = None
            raise subprocess.TimeoutExpired("load", timeout)
        if self.mode == "timeout":
            self.loader.poll.return_value = None
            raise subprocess.TimeoutExpired("load", timeout)
        for index, start in enumerate((10, 25)):
            append_jsonl(self.records / "load.jsonl", {
                "record": "load", "windowIndex": index, "window": window(start, start + 15),
            })
        if self.mode == "stale":
            self.tick(3, 10)  # 仅边界接触不构成交集
        elif self.mode == "late":
            self.tick(3, 41)
        else:
            self.tick(3, 18)
            if self.mode != "missing-tail":
                self.tick(18, 33)
                self.tick(33, 48)
        summary = {"windowsPlanned": 2, "windowsWritten": 2, "stoppedEarly": False,
                   "verification": {"consistent": self.mode != "bad", "validWindows": 2}}
        return json.dumps({"ok": True, "summary": summary}), ""

    @contextlib.contextmanager
    def processes(self):
        deploy = {"ok": True, "version": "v1", "digest": "sha256:abc",
                  "paramsSha256": "a" * 64, "manifestSha256": "b" * 64,
                  "budget": {"businessQuota": {"requests.cpu": "3"}}}
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
                ["deploy"], 0, json.dumps(deploy), "")), \
                patch.object(subprocess, "Popen", side_effect=self.start), \
                patch.object(batch, "OBSERVE_WARMUP_SECONDS", 0.05), \
                patch.object(batch, "OBSERVE_DRAIN_SECONDS", 0.05):
            yield

    def invoke(self, mode):
        self.mode = mode
        output = io.StringIO()
        with self.processes(), contextlib.redirect_stdout(output):
            code = main(["run", "--matrix", str(self.matrix), "--output-dir", str(self.output),
                         "--timeout", "0.02" if mode == "timeout" else "5"])
        return code, json.loads(output.getvalue())

    def failure(self, mode, expected):
        code, payload = self.invoke(mode)
        self.assertEqual(code, 1, payload)
        self.assertEqual(payload["error"]["code"], expected)
        run = read_json(self.output / "runs.json")["runs"][0]
        self.assertEqual(run["error"]["code"], expected)
        self.assertFalse((self.records.parent / "manifest.json").exists())
        return run

    def test_full_entry_offset_windows_without_scaling(self):
        code, payload = self.invoke("normal")
        self.assertEqual(code, 0, payload)
        self.observer.terminate.assert_called_once()
        self.observer.wait.assert_called_once()
        self.assertTrue(read_json(self.output / "runs.json")["runs"][0]["ok"])
        files = read_json(self.records.parent / "manifest.json")["files"]
        self.assertIn(Path("records/cluster.jsonl"), list(map(Path, files)))
        self.assertIn(Path("records/load.jsonl"), list(map(Path, files)))
        for name in files:
            self.assertTrue((self.records.parent / name).read_bytes())

    def test_dead_observer_with_existing_baseline_blocks_load(self):
        self.failure("baseline-exit", "observe_exited")
        self.loader.communicate.assert_not_called()

    def test_partial_baseline_timeout_blocks_load(self):
        self.failure("partial-baseline", "observe_baseline_failed")
        self.loader.communicate.assert_not_called()
        self.observer.terminate.assert_called_once()

    def test_early_exit_stops_load_and_keeps_exit_code(self):
        run = self.failure("early", "observe_exited")
        self.assertIn("17", run["error"]["message"])
        self.loader.kill.assert_called_once()
        self.loader.wait.assert_called_once()

    def test_unsolicited_clean_exit_also_fails(self):
        self.failure("early-zero", "observe_exited")
        self.loader.kill.assert_called_once()

    def test_cancel_during_load_reaps_both_processes(self):
        self.mode = "cancel-load"
        self.stop = Event()
        with self.processes():
            result = batch.run_matrix({"runs": [self.run_spec]}, output_dir=self.output,
                                      stop_event=self.stop)
        self.assertEqual(result[0]["error"]["code"], "cancelled")
        self.loader.kill.assert_called_once()
        self.observer.terminate.assert_called_once()

    def test_load_timeout_reaps_both_processes(self):
        self.failure("timeout", "timeout")
        self.loader.kill.assert_called_once()
        self.observer.terminate.assert_called_once()

    def test_stop_during_baseline(self):
        self.mode = "cancel"
        self.stop = Event()
        with self.processes():
            result = batch.run_matrix({"runs": [self.run_spec]}, output_dir=self.output,
                                      stop_event=self.stop)
        self.assertEqual(result[0]["error"]["code"], "cancelled")
        self.observer.terminate.assert_called_once()
        self.loader.communicate.assert_not_called()

    def test_keyboard_interrupt_during_baseline(self):
        code, payload = self.invoke("interrupt")
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "interrupted")
        self.observer.terminate.assert_called_once()

    def test_no_pods_during_load(self):
        self.failure("pods", "capture_incomplete")

    def test_only_baseline_has_budget(self):
        self.failure("budget", "capture_incomplete")

    def test_target_missing_during_load(self):
        self.failure("carts", "capture_incomplete")

    def test_invalid_target_cannot_cover_load(self):
        self.failure("invalid", "capture_incomplete")

    def test_formal_run_rejects_partial_target_even_with_pod_uid(self):
        self.failure("partial", "capture_incomplete")

    def test_samples_before_load_only(self):
        self.failure("stale", "capture_incomplete")

    def test_sample_after_load_cannot_cover_entire_run(self):
        self.failure("late", "capture_incomplete")

    def test_missing_last_window(self):
        self.failure("missing-tail", "capture_incomplete")

    def test_inconsistent_load_keeps_error(self):
        self.failure("bad", "capture_incomplete")

    def test_existing_records_rejected_before_deployment(self):
        self.records.mkdir(parents=True)
        self.tick(0, 10)
        self.failure("normal", "records_in_use")
        self.loader.communicate.assert_not_called()

    def test_rerun_cannot_replace_archive(self):
        self.assertEqual(self.invoke("normal")[0], 0)
        original = (self.output / "runs.json").read_bytes()
        self.assertNotEqual(self.invoke("normal")[0], 0)
        self.assertEqual((self.output / "runs.json").read_bytes(), original)
