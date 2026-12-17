"""前台命令的信号收尾、基线失败和单一写入者验证。"""
import io
import json
import signal
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from lib.storage import read_json, read_jsonl

from cli.services import sampling
from . import sampler


class ObserveCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.records = Path(tmp.name) / "records"
        self.handlers = {}
        session = patch.object(sampler, "Session")
        signals = patch.object(signal, "signal", side_effect=self.handlers.__setitem__)
        session.start()
        signals.start()
        self.addCleanup(session.stop)
        self.addCleanup(signals.stop)

    def invoke(self):
        stream = io.StringIO()
        with redirect_stdout(stream), redirect_stderr(io.StringIO()):
            code = sampler.run(records_dir=self.records)
        return code, json.loads(stream.getvalue())

    def test_failed_baseline_does_not_emit_success_or_records(self):
        with patch.object(sampling, "start_sampling", side_effect=sampling.BaselineError("unavailable")):
            code, payload = self.invoke()
        self.assertEqual(code, 1)
        self.assertEqual(payload["error"]["code"], "baseline_failed")
        self.assertFalse(self.records.exists())

    def test_stop_finishes_current_batch_and_writes_summary(self):
        batch = sampling.SampleBatch([{"record": "cluster", "kind": "budget"}],
                                     [{"record": "events", "category": "scaling"}])

        def sample():
            self.handlers[signal.SIGINT](signal.SIGINT, None)
            return batch

        instance = Mock(interval=15)
        instance.sample.side_effect = sample
        with patch.object(sampling, "start_sampling", return_value=instance):
            code, payload = self.invoke()
        self.assertEqual(code, 0)
        self.assertEqual(payload["command"], "observe")
        self.assertEqual(payload["samples"], 1)
        self.assertEqual(payload["summary"], read_json(self.records / "summary.json"))
        self.assertEqual(read_jsonl(self.records / "cluster.jsonl"), batch.cluster)
        self.assertEqual(read_jsonl(self.records / "events.jsonl"), batch.events)
        self.assertFalse((self.records / "load.jsonl").exists())
