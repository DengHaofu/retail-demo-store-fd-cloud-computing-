"""部署探针的装配边界。"""
import unittest
from unittest.mock import Mock, patch

from cli.services import probes

from . import probes as command


class ProbeAdapterTest(unittest.TestCase):
    def test_only_cluster_namespace_and_callbacks_cross_the_command_boundary(self):
        env = Mock(namespace="demo")
        with patch.object(probes, "metrics_count", return_value=(7, "raw")) as read:
            self.assertEqual(command.metrics_count(env, {"id": "p"}, "catalog"), (7, "raw"))
        tools = probes.ProbeTools(
            cluster=env.cluster, namespace=env.namespace, forward=env.forward,
            save=env.save, write_text=env.write_text, check_lease=env.check_lease,
        )
        read.assert_called_once_with(tools, {"id": "p"}, "catalog")
