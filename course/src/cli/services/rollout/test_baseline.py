"""直接以部署清单验证总额和逐副本放置，不启动集群。"""
import unittest
from unittest.mock import Mock, patch

from cli.services import ServiceError
from lib.kubernetes import Cluster

from .baseline import preflight


class PreflightTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock(spec_set=Cluster)
        self.cluster.get_optional.return_value = {"metadata": {"name": "store"}}
        self.cluster.get.return_value = {"items": []}
        self.ops = Mock()
        self.ops.validate_cluster.return_value = [
            {"metadata": {"name": node}, "status": {"allocatable": {"cpu": "1", "memory": "256Mi"}}}
            for node in ("worker1", "worker2")
        ]
        self.ops.control.namespace = "store"
        self.ops.control.cluster = self.cluster
        self.ops.control.save.side_effect = lambda name, value: value
        self.spec = {"replicas": 2, "template": {"spec": {"containers": [
            {"resources": {"requests": {"cpu": "600m", "memory": "160Mi"}}}
        ]}}}
        self.quota = {"requests.cpu": "2", "requests.memory": "512Mi"}
        self.items = [{"kind": "Deployment", "metadata": {"name": "catalog"}, "spec": self.spec},
                      {"kind": "ResourceQuota", "spec": {"hard": self.quota}}]

    def test_two_replicas_can_be_placed_on_different_workers(self):
        result = preflight(self.ops, self.items, switching=True)
        self.assertEqual((result["baselineCpuMilli"], result["baselineMemoryMi"]), (1200, 320))
        self.assertEqual(set(result["illustrativePlacement"].values()), {"worker1", "worker2"})

    def test_rejects_insufficient_quota_before_switch(self):
        for key, limit in (("requests.cpu", "1"), ("requests.memory", "300Mi")):
            with self.subTest(resource=key), patch.dict(self.quota, {key: limit}), \
                 self.assertRaisesRegex(ServiceError, "budget cannot fit"):
                preflight(self.ops, self.items, switching=True)
        self.ops.control.save.assert_not_called()
        self.cluster.apply.assert_not_called()

    def test_total_fits_but_no_worker_is_free_for_third_replica(self):
        self.spec["replicas"] = 3
        with self.assertRaisesRegex(ServiceError, "No worker can fit catalog"):
            preflight(self.ops, self.items, switching=True)

    def test_omitted_replicas_keeps_single_workload_evidence(self):
        del self.spec["replicas"]
        result = preflight(self.ops, self.items, switching=True)
        self.assertEqual(result["baselineCpuMilli"], 600)
        self.assertEqual(set(result["illustrativePlacement"]), {"catalog"})
