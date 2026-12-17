"""归档布局与外部记录收集的离线测试。"""
import tempfile
import unittest
from pathlib import Path

from experiments import archive


class ArchiveTest(unittest.TestCase):
    def test_attempt_dirs_are_distinct(self):
        first = archive.attempt_dir(Path("out"), "B0", 1)
        second = archive.attempt_dir(Path("out"), "B0", 2)
        self.assertNotEqual(first / "records", second / "records")

    def test_archive_collects_external_records(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            external = root / "external"
            attempt = root / "archive" / "B0" / "attempt-1"
            paths = [Path("records/load.jsonl"), Path("raw/window-0000.log")]
            for path in paths:
                (external / path).parent.mkdir(parents=True)
                (external / path).write_text("{}\n", encoding="utf-8")
            files = archive.collect_archive(attempt, external / "records")
            self.assertCountEqual(map(Path, files), paths)
            for path in paths:
                self.assertEqual((attempt / path).read_bytes(), (external / path).read_bytes())
