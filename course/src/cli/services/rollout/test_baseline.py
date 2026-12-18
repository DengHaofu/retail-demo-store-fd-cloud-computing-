"""直接以部署清单验证总额和逐副本放置，不启动集群。"""
import unittest
from unittest.mock import Mock, patch

from cli.services import ServiceError
from lib.kubernetes import Cluster

from .baseline import install_baseline, preflight
from .modes import fixed, hpa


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


class ReplicaInitializationTests(unittest.TestCase):
    def setUp(self):
        self.ops = Mock()
        self.ops.catalog.business_services = ["catalog", "carts", "ui"]
        self.ops.catalog.restore_volumes = []
        self.control = self.ops.control
        self.control.namespace = "shop"
        self.control.targets = ["catalog", "carts"]
        self.control.params.return_value = {"replicas": {"catalog": 2, "carts": 1}}
        self.cluster = self.control.cluster
        self.items = [{"kind": "Deployment", "metadata": {"name": name}, "spec": {"replicas": count}}
                      for name, count in (("catalog", 2), ("carts", 1), ("ui", 1))]
        self.live = {"catalog": 2, "carts": 1, "ui": 1}
        self.cluster.get.side_effect = lambda kind, namespace: {"items": [
            {"metadata": {"name": name}, "spec": {"replicas": count}} for name, count in self.live.items()
        ]}
        self.mode = self.enterContext(patch("cli.services.rollout.baseline.live_mode", return_value="fixed"))
        self.verify = self.enterContext(patch("cli.services.rollout.baseline.verify_baseline"))

    def test_corrects_only_remaining_drift_before_wait_and_verification(self):
        self.live["carts"] = 3
        events = []
        self.cluster.scale.side_effect = lambda *a, **kw: events.append("scale")
        self.cluster.wait_workload.side_effect = lambda *a, **kw: events.append("wait")
        self.verify.side_effect = lambda ops: events.append("verify")
        install_baseline(self.ops, self.items)
        self.cluster.scale.assert_called_once_with("deployment", "carts", 1, namespace="shop")
        self.assertEqual(events, ["scale", "wait", "wait", "wait", "verify"])
        self.cluster.wait_workload.assert_any_call("deployment", "catalog", namespace="shop", replicas=2)
        self.cluster.wait_workload.assert_any_call("deployment", "carts", namespace="shop", replicas=1)

    def test_non_target_manual_scale_is_also_restored(self):
        self.live["ui"] = 0
        install_baseline(self.ops, self.items)
        self.cluster.scale.assert_called_once_with("deployment", "ui", 1, namespace="shop")
        self.cluster.get.assert_called_once_with("deployment", namespace="shop")

    def test_drivers_do_not_repeat_scale_or_wait_after_installation(self):
        install_baseline(self.ops, self.items)
        with (patch.object(fixed, "assert_only_owner"), patch.object(hpa, "assert_only_owner"),
              patch.object(hpa, "check")):
            fixed.start(self.control)
            hpa.start(self.control)
        self.cluster.scale.assert_not_called()
        self.assertEqual(self.cluster.wait_workload.call_count, 3)
        self.verify.assert_called_once_with(self.ops)

    def test_active_owner_blocks_drift_correction(self):
        self.live["catalog"] = 5
        self.mode.return_value = "hpa"
        with self.assertRaisesRegex(ServiceError, "active controller"):
            install_baseline(self.ops, self.items)
        self.cluster.scale.assert_not_called()

    def test_lease_lost_after_apply_blocks_drift_correction(self):
        self.live["catalog"] = 5

        def apply(items, *, dry_run):
            if items and not dry_run:
                self.control.check_lease.side_effect = ServiceError("lost lease")

        self.cluster.apply.side_effect = apply
        with self.assertRaisesRegex(ServiceError, "lost lease"):
            install_baseline(self.ops, self.items)
        self.cluster.scale.assert_not_called()
        self.verify.assert_not_called()
