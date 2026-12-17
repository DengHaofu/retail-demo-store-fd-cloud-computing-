"""批量编排与子进程调用的离线测试。"""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from experiments import batch


class InvokeCliTest(unittest.TestCase):
    def test_timeout_returns_structured_failure(self):
        with patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired(["cli"], 5)):
            result = batch.invoke_cli(("status",), timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "timeout")

    def test_non_json_stdout_is_rejected(self):
        completed = subprocess.CompletedProcess(["cli"], 0, "not json at all", "")
        with patch.object(subprocess, "run", return_value=completed):
            result = batch.invoke_cli(("status",), timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "invalid_stdout")

    def test_ok_false_payload_marks_failure(self):
        payload = {"ok": False, "error": {"code": "runtime"}}
        completed = subprocess.CompletedProcess(["cli"], 0, json.dumps(payload), "")
        with patch.object(subprocess, "run", return_value=completed):
            result = batch.invoke_cli(("deploy", "fixed"), timeout=5)
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["code"], "runtime")

    def test_success_is_ok(self):
        payload = {"ok": True, "command": "status"}
        completed = subprocess.CompletedProcess(["cli"], 0, json.dumps(payload), "")
        with patch.object(subprocess, "run", return_value=completed):
            result = batch.invoke_cli(("status",), timeout=5)
        self.assertTrue(result["ok"])
        self.assertEqual(result["exitCode"], 0)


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

    def test_counts_and_verification_must_be_explicit(self):
        for changes in ({"windowsWritten": True, "windowsPlanned": 1},
                        {"windowsWritten": 0, "windowsPlanned": 0},
                        {"verification": {"validWindows": 8}},
                        {"verification": {"consistent": True, "validWindows": 7}}):
            with self.subTest(changes=changes):
                self.assertIsNotNone(batch._check_capture(self._summary(**changes)))


class RetryIsolationTest(unittest.TestCase):
    """P1-4：每次尝试用独立目录，重试不追加上一次的窗口。"""

    def test_explicit_records_dir_wins(self):
        run = {"recordsDir": "custom/records"}
        self.assertEqual(batch._records_dir(run, Path("attempt")),
                         Path("custom/records"))


if __name__ == '__main__':
    unittest.main()
