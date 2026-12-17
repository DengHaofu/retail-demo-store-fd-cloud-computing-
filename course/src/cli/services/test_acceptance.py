"""用集群替身检查预算、共享状态和后端重启的验收边界。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call

from lib.kubernetes import Cluster, KubernetesError

from . import ServiceError, acceptance


class BudgetProbeTest(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock(spec=Cluster)
        self.cluster.create.side_effect = KubernetesError("exceeded quota")
        self.cluster.get_optional.return_value = None
        self.quota = {"hard": {"requests.cpu": "2"}, "used": {"requests.cpu": "500m"}}
        self.pending = {
            "metadata": {"uid": "pending-uid"},
            "status": {"phase": "Pending", "conditions": [
                {"reason": "Unschedulable", "message": "Insufficient cpu"},
            ]},
        }
        self.cluster.get.side_effect = [{"status": self.quota}, self.pending]
        self.cluster.wait_for.side_effect = lambda label, predicate, **kw: predicate()
        self.settings = SimpleNamespace(cluster_config={
            "images": {"helper": "probe-image"},
            "nodes": [{"name": "worker1", "role": "worker"}, {"name": "cp", "role": "control-plane"}],
        })
        self.catalog = SimpleNamespace(namespace="shop", business_services=["carts"],
                                       quota={"metadata": {"name": "shop-quota"}})
        self.cluster.read_resources.return_value = {"nodeResources": [
            {"name": "worker1", "freeCpuMilli": "750.5"}, {"name": "cp", "freeCpuMilli": "2500"},
        ]}
        self.save, self.check_write = Mock(), Mock()

    def probe(self):
        return acceptance.probe_budget(
            self.cluster, self.settings, self.catalog, check_write=self.check_write,
            on_pending=self.save,
        )

    def test_rejection_and_pending_use_distinct_probes_and_only_worker_capacity(self):
        self.assertEqual(self.probe(), {
            "quotaRejection": "exceeded quota", "pendingPodUid": "pending-uid", "pendingCpuRequestMilli": 752,
        })
        self.cluster.read_resources.assert_called_once_with(namespace="shop", deployments=["carts"])
        rejected = self.cluster.create.call_args.args[0]
        pending, = self.cluster.apply.call_args.args[0]
        self.assertEqual(rejected["spec"]["containers"][0]["resources"]["requests"]["cpu"], "4000m")
        self.assertEqual(pending["spec"]["containers"][0]["resources"]["requests"]["cpu"], "752m")
        self.assertNotEqual(rejected["metadata"]["name"], pending["metadata"]["name"])
        self.save.assert_called_once_with(self.pending)
        self.cluster.delete.assert_called_once_with("pod", pending["metadata"]["name"], namespace="shop", wait=True)

    def test_unexpected_admission_removes_only_the_rejected_probe(self):
        self.cluster.create.side_effect = None
        with self.assertRaisesRegex(AssertionError, "admitted unexpectedly"):
            self.probe()
        name = self.cluster.create.call_args.args[0]["metadata"]["name"]
        self.cluster.delete.assert_called_once_with("pod", name, namespace="shop")
        self.cluster.apply.assert_not_called()

    def test_unrelated_error_does_not_count_as_quota_rejection(self):
        self.cluster.create.side_effect = KubernetesError("forbidden")
        with self.assertRaisesRegex(ServiceError, "quota admission"):
            self.probe()
        self.cluster.read_resources.assert_not_called()
        self.cluster.apply.assert_not_called()
        self.cluster.delete.assert_not_called()

    def test_no_room_for_pending_probe_under_quota(self):
        self.quota["hard"]["requests.cpu"] = "1252m"
        with self.assertRaisesRegex(ServiceError, "No safe"):
            self.probe()
        self.cluster.apply.assert_not_called()

    def test_pending_timeout_still_cleans_up(self):
        self.cluster.wait_for.side_effect = KubernetesError("timeout")
        with self.assertRaisesRegex(KubernetesError, "timeout"):
            self.probe()
        self.save.assert_not_called()
        self.cluster.delete.assert_called_once()

    def test_lost_lease_skips_cleanup(self):
        def lose_lease(pod):
            self.check_write.side_effect = ServiceError("lease lost")

        self.save.side_effect = lose_lease
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.probe()
        self.cluster.delete.assert_not_called()


class WorkloadProbeTest(unittest.TestCase):
    def test_restart_requires_nonempty_disjoint_pods_before_readiness(self):
        cluster = Mock(spec=Cluster)
        old, new = {"metadata": {"uid": "old"}}, {"metadata": {"uid": "new"}}
        cluster.workload_pods.side_effect = [[old], [], [old, new], [new], [new]]

        def wait_for(label, predicate, **kwargs):
            self.assertFalse(predicate())
            self.assertFalse(predicate())
            self.assertTrue(predicate())

        cluster.wait_for.side_effect = wait_for
        result = acceptance.restart_backend(
            cluster, "shop", {"kind": "statefulset", "workload": "orders-db"}, check_write=Mock(),
        )
        self.assertEqual(result, {"backend": "orders-db", "oldPodUids": ["old"], "newPodUids": ["new"]})
        cluster.wait_workload.assert_called_once_with("statefulset", "orders-db", namespace="shop", replicas=1)

    def test_shared_check_restores_in_reverse_order_even_on_read_failure(self):
        cluster = Mock(spec=Cluster)
        cluster.workload_pods.return_value = [{"status": {"podIP": "127.0.0.1"}}]
        with self.assertRaisesRegex(ServiceError, "Cross-replica"):
            acceptance.check_shared_replicas(
                cluster, "shop", {"customer": "c", "cart": ["item"]},
                check_write=Mock(), read_http=Mock(return_value=[]),
                metrics_count=Mock(), burst=Mock(), on_metrics=Mock(),
            )
        self.assertEqual(cluster.scale.call_args_list, [
            call("deployment", name, count, namespace="shop")
            for count, order in ((2, ("catalog", "carts", "checkout")), (1, ("checkout", "carts", "catalog")))
            for name in order
        ])

    def test_shared_check_stops_after_lease_loss_even_during_cleanup(self):
        cluster, check_write = Mock(spec=Cluster), Mock()

        def lose_lease(*args, **kwargs):
            check_write.side_effect = ServiceError("lease lost")

        cluster.wait_workload.side_effect = lose_lease
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            acceptance.check_shared_replicas(
                cluster, "shop", {}, check_write=check_write, read_http=Mock(),
                metrics_count=Mock(), burst=Mock(), on_metrics=Mock(),
            )
        cluster.scale.assert_called_once_with("deployment", "catalog", 2, namespace="shop")

    def test_snapshot_keeps_pending_pod_and_missing_hpa(self):
        cluster = Mock(spec=Cluster)
        cluster.get_optional.return_value = None
        cluster.get.return_value = {"spec": {"replicas": 1}}
        cluster.workload_pods.return_value = [{"metadata": {"uid": "p"}, "status": {"phase": "Pending"}}]
        row = acceptance.hpa_snapshot(cluster, "shop", "carts")
        self.assertEqual((row["desired"], row["actual"], row["ready"], row["hpa"]), (1, 0, 0, None))
        self.assertEqual(row["pods"], [{"uid": "p", "phase": "Pending", "conditions": []}])


if __name__ == "__main__":
    unittest.main()
