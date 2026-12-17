"""压测命令遇到执行器故障和停止信号时仍交付已完成窗口及摘要。"""
import io
import json
import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from lib.storage import read_json, read_jsonl

from . import runner


class LoadCommandTest(unittest.TestCase):
    def test_interrupt_preserves_window_and_raw_result(self):
        session = Mock(namespace="retail")
        session.cluster.workload_pods.return_value = [{
            "metadata": {"name": "checkout-x"},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]},
        }]
        handlers = {}

        def execute(*args, **kwargs):
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            raise RuntimeError("executor offline")

        session.cluster.exec.side_effect = execute
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "load.json"
            path.write_text(json.dumps({
                "phases": [{"name": "step", "rps": 1, "durationSeconds": 30}],
            }), encoding="utf-8")
            records = root / "records"
            stream = io.StringIO()
            with patch.object(runner, "Session", return_value=session), \
                 patch.object(signal, "signal", side_effect=handlers.__setitem__), \
                 redirect_stdout(stream), redirect_stderr(io.StringIO()):
                code = runner.run(plan=path, records_dir=records)
            self.assertEqual(code, 0)
            payload = json.loads(stream.getvalue())
            self.assertEqual(payload["command"], "load run")
            report = read_json(records / "load-summary.json")
            self.assertEqual(payload["summary"], report)
            self.assertEqual((report["windowsWritten"], report["windowsPlanned"]), (1, 2))
            self.assertTrue(report["stoppedEarly"])
            self.assertFalse(report["verification"]["consistent"])
            self.assertEqual((root / "raw/window-0000.log").read_text(encoding="utf-8"), "executor offline")
            record, = read_jsonl(records / "load.jsonl")
            self.assertFalse(record["window"]["valid"])
            self.assertNotIn("issued", record)
            self.assertFalse((records / "cluster.jsonl").exists())
            self.assertFalse((records / "events.jsonl").exists())

        session.cluster.exec.assert_called_once()
        script = session.cluster.exec.call_args.kwargs["stdin"]
        self.assertIn("const PARAMS = {", script)
        self.assertIn('"windowSeconds":15', script)
        self.assertIn("require('http')", script)
