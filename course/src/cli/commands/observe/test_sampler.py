"""cli.commands.observe.sampler 的离线测试：预算窗口有效性，不访问集群。"""
import unittest
from unittest import mock

from cli.commands.observe import sampler


class _Cluster:
    def nodes(self):
        return [{
            "metadata": {"name": "node-1"},
            "status": {"allocatable": {"cpu": "1", "memory": "1Gi"}},
        }]

    def get(self, resource, **kwargs):  # noqa: ARG002
        return {"items": []}


class _Session:
    namespace = "retail-dev"
    cluster = _Cluster()


class BudgetValidityTest(unittest.TestCase):
    def test_first_window_is_invalid_even_with_usage(self):
        with mock.patch.object(sampler.metrics, "node_usage",
                               return_value={"node-1": {"cpuMilli": 10, "memoryMi": 20}}):
            budget = sampler._budget(_Session(), first_window=True)
        validity = budget["windowValidity"]
        self.assertFalse(validity["valid"])
        self.assertFalse(validity["partial"])
        self.assertEqual(validity["reason"], sampler.FIRST_WINDOW_REASON)

    def test_subsequent_window_with_usage_is_valid(self):
        with mock.patch.object(sampler.metrics, "node_usage",
                               return_value={"node-1": {"cpuMilli": 10, "memoryMi": 20}}):
            budget = sampler._budget(_Session(), first_window=False)
        validity = budget["windowValidity"]
        self.assertTrue(validity["valid"])
        self.assertFalse(validity["partial"])
        self.assertIsNone(validity["reason"])

    def test_usage_error_is_invalid_and_partial(self):
        with mock.patch.object(sampler.metrics, "node_usage",
                               side_effect=RuntimeError("metrics down")):
            budget = sampler._budget(_Session(), first_window=False)
        validity = budget["windowValidity"]
        self.assertFalse(validity["valid"])
        self.assertTrue(validity["partial"])
        self.assertIn("metrics-server", validity["reason"])


if __name__ == "__main__":
    unittest.main()
