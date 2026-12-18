"""cli.services.records 的离线测试：路径展示与收尾汇总。"""
import tempfile
import unittest
from pathlib import Path

from lib.storage import append_jsonl

from cli.services import records


class EvidenceRelTest(unittest.TestCase):
    def test_fallback_outside_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(records.evidence_rel(Path(tmp) / "a.json"),
                             str(Path(tmp) / "a.json"))

    def test_inside_repo_is_relative(self):
        from cli.services.shared.settings import REPO_ROOT
        path = REPO_ROOT / "course" / "src" / "cli" / "services" / "records.py"
        self.assertEqual(records.evidence_rel(path),
                         str(Path("course/src/cli/services/records.py")))


class SummarizeTest(unittest.TestCase):
    def test_summary_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            records_dir = Path(tmp)
            append_jsonl(records_dir / "cluster.jsonl", {
                "record": "cluster", "kind": "service", "service": "catalog", "ts": "t1",
                "window": {"valid": True, "start": "a", "end": "b"}})
            append_jsonl(records_dir / "cluster.jsonl", {
                "record": "cluster", "kind": "service", "service": "carts", "ts": "t2",
                "window": {"valid": False, "start": "a", "end": "b"}})
            append_jsonl(records_dir / "events.jsonl", {
                "record": "events", "category": "scaling", "ts": "t1"})
            summary = records.summarize(records_dir=records_dir)
            self.assertEqual(summary["files"]["cluster.jsonl"]["records"], 2)
            self.assertEqual(summary["files"]["cluster.jsonl"]["invalidWindows"], 1)
            self.assertEqual(summary["files"]["events.jsonl"]["categories"], {"scaling": 1})
            self.assertTrue((records_dir / "summary.json").is_file())


if __name__ == "__main__":
    unittest.main()
