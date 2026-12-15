"""continuity/scenario 的离线测试；不访问集群、不起子进程。"""
import tempfile
import unittest
from pathlib import Path

from experiments.continuity import ContinuityError, scenario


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


if __name__ == "__main__":
    unittest.main()
