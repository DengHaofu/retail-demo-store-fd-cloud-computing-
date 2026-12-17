"""实验矩阵校验的离线测试；不访问集群。"""
import json
import tempfile
import unittest
from pathlib import Path

from experiments import matrix as matrix_module


class MatrixTest(unittest.TestCase):
    def _write(self, directory, payload):
        path = Path(directory) / "matrix.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _valid(self):
        return {
            "experimentId": "E01",
            "conditions": {"version": "v1.6.3", "imageDigest": "sha256:" + "a" * 64,
                           "loadParams": {"rps": 2}, "nodeBudget": {"workers": 2},
                           "loadLocation": "pod/checkout-abc"},
            "runs": [
                {"label": "B0", "mode": "fixed", "paramsSha256": "b" * 64,
                 "manifestSha256": "c" * 64, "recordsDir": "rec/b0",
                 "plan": "plans/b0.json"},
                {"label": "B1", "mode": "hpa", "paramsSha256": "d" * 64,
                 "manifestSha256": "e" * 64, "recordsDir": "rec/b1",
                 "plan": "plans/b1.json"},
            ],
        }

    def test_valid_matrix_round_trips(self):
        with tempfile.TemporaryDirectory() as directory:
            loaded = matrix_module.load_matrix(self._write(directory, self._valid()))
        self.assertEqual(loaded["experimentId"], "E01")
        self.assertEqual([run["label"] for run in loaded["runs"]], ["B0", "B1"])

    def test_missing_top_level_field_is_rejected(self):
        payload = self._valid()
        payload.pop("runs")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(matrix_module.MatrixError):
                matrix_module.load_matrix(self._write(directory, payload))

    def test_duplicate_labels_are_rejected(self):
        payload = self._valid()
        payload["runs"][1]["label"] = "B0"
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(matrix_module.MatrixError):
                matrix_module.load_matrix(self._write(directory, payload))

    def test_run_without_hashes_is_rejected(self):
        payload = self._valid()
        payload["runs"][0].pop("paramsSha256")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(matrix_module.MatrixError):
                matrix_module.load_matrix(self._write(directory, payload))

    def test_empty_runs_is_rejected(self):
        payload = self._valid()
        payload["runs"] = []
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(matrix_module.MatrixError):
                matrix_module.load_matrix(self._write(directory, payload))


if __name__ == '__main__':
    unittest.main()
