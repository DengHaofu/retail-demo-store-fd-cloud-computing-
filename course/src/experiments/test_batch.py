"""批量编排、子进程调用与归档布局的离线测试；不访问集群。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from experiments import archive, batch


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
        first = archive.attempt_dir(output, "B0", 1)
        second = archive.attempt_dir(output, "B0", 2)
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
            files = archive.collect_archive(attempt, external)
        self.assertIn("records/load.jsonl", [f.replace("\\", "/") for f in files])
        self.assertTrue(any("window-0000.log" in f for f in files))


if __name__ == '__main__':
    unittest.main()
