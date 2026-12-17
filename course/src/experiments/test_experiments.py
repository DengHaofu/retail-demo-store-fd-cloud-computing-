"""experiments 入口的离线测试；不起子进程、不访问集群。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from experiments.__main__ import main
from lib.storage import append_jsonl, read_json


class EntryPointTest(unittest.TestCase):
    def test_continuity_reports_invalid_trigger_window_in_json_and_stdout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            append_jsonl(root / "events.jsonl", {
                "record": "events", "category": "scaling", "source": "scale",
                "service": "carts", "at": "2026-01-01T00:00:10Z", "from": 2, "to": 1,
            })
            append_jsonl(root / "load.jsonl", {
                "record": "load", "windowIndex": 5,
                "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-01T00:00:15Z",
                           "valid": False, "reason": "executor timed out"},
            })
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = main(["continuity-analyze", "--records-dir", str(root),
                             "--output-dir", str(root / "out")])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            result = read_json(root / "out" / "continuity.json")
        self.assertEqual(payload["service"], "carts")
        self.assertEqual(payload["transitions"], result["transitions"])
        window = result["transitions"][0]["window"]
        self.assertFalse(window["valid"])
        self.assertEqual(window["reason"], "executor timed out")
        self.assertIsNone(window["results"]["timeout"])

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


if __name__ == '__main__':
    unittest.main()
