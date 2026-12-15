"""experiments 入口的离线测试；不起子进程、不访问集群。"""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from experiments.__main__ import main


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


if __name__ == '__main__':
    unittest.main()
