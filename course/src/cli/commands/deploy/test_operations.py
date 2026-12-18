"""验证命令只向商城探针传递集群客户端、命名空间和必要的回调。"""
import unittest
from unittest.mock import Mock

from cli.services import probes

from .operations import probe_tools


class ProbeAdapterTest(unittest.TestCase):
    def test_only_cluster_namespace_and_callbacks_cross_the_command_boundary(self):
        env = Mock(namespace="demo")
        tools = probes.ProbeTools(
            cluster=env.cluster, namespace=env.namespace, forward=env.forward,
            save=env.save, write_text=env.write_text, check_lease=env.check_lease,
        )
        self.assertEqual(probe_tools(env), tools)
