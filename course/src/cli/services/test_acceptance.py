"""模拟集群和负载，验证平台验收的判断依据及异常时的清理和恢复流程。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from lib.kubernetes import Cluster, KubernetesError

from . import ControllerUnavailable, ServiceError, acceptance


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


class HpaTest(unittest.TestCase):
    def setUp(self):
        self.tools = SimpleNamespace(cluster=Mock(spec=Cluster), namespace="shop", check_lease=Mock(), save=Mock())
        self.tools.cluster.base_args.return_value = ["kubectl"]
        self.tools.cluster.wait_for.side_effect = lambda label, predicate, **kw: self.assertTrue(predicate())
        self.settings = Mock()
        self.settings.params.return_value = {"replicas": {"carts": 1}, "minReplicas": 1}
        self.switch = Mock()
        self.seed = self.enterContext(patch("cli.services.probes.seed", return_value={"customer": "c"}))
        self.rows = [{"ready": n, "actual": n, "desired": n} for n in (1, 2, 1)]
        self.enterContext(patch.object(acceptance, "hpa_snapshot", side_effect=self.rows))
        self.outputs = {"carts-b0": 'log\n{"completed": 1}', "carts-b1": '{"completed": 2}'}
        self.sleep = Mock()

    def load(self, label, args, tick):
        self.assertIn("http://carts/carts/c/items", args[-1])
        tick()
        return 0, self.outputs[label]

    def verify(self):
        return acceptance.verify_hpa(
            self.tools, self.settings, "carts", metrics_available=lambda: True, switch=self.switch,
            script="script", run_load=self.load, sleep=self.sleep,
        )

    def test_complete_hpa_timeline_and_cleanup(self):
        result = self.verify()
        self.assertEqual(result["maxReady"], 2)
        self.assertEqual(result["hpaLoad"], {"completed": 2})
        self.assertEqual([row["phase"] for row in result["timeline"]], ["B0", "B1-load", "B1-idle"])
        self.assertEqual(self.switch.call_args_list, [call("hpa"), call("fixed")])

    def test_no_baseline_requests_prevents_switch(self):
        self.outputs["carts-b0"] = '{"completed": 0}'
        with self.assertRaises(ServiceError):
            self.verify()
        self.switch.assert_not_called()

    def test_bad_b1_output_still_restores_fixed(self):
        self.outputs["carts-b1"] = "not JSON"
        with self.assertRaises(ServiceError):
            self.verify()
        self.assertEqual(self.switch.call_args_list, [call("hpa"), call("fixed")])

    def test_no_expansion_fails_before_downscale(self):
        self.rows[1]["ready"] = 1
        with self.assertRaisesRegex(ServiceError, "expansion"):
            self.verify()
        self.tools.cluster.wait_for.assert_not_called()
        self.assertEqual(self.switch.call_args_list, [call("hpa"), call("fixed")])

    def test_downscale_timeout_preserves_original_failure(self):
        self.tools.cluster.wait_for.side_effect = TimeoutError("no downscale")
        with self.assertRaisesRegex(TimeoutError, "no downscale"):
            self.verify()
        self.assertEqual(self.switch.call_args_list, [call("hpa"), call("fixed")])

    def test_lost_lease_stops_writes(self):
        self.switch.side_effect = lambda mode: setattr(self.tools.check_lease, "side_effect", ServiceError("lost"))
        with self.assertRaisesRegex(ServiceError, "lost"):
            self.verify()
        self.switch.assert_called_once_with("hpa")


class AcceptanceTests(unittest.TestCase):
    def test_persistence_stops_after_lost_order(self):
        tools = SimpleNamespace(cluster=Mock(spec=Cluster), namespace="shop", check_lease=Mock())
        with (patch("cli.services.probes.seed", return_value={"customer": "c"}),
              patch("cli.services.probes.smoke", return_value={"createdOrderId": "order"}),
              patch("cli.services.probes.assert_seed"),
              patch("cli.services.probes.order_ids", side_effect=[{"order"}, set()]),
              patch.object(acceptance, "restart_backend") as restart,
              self.assertRaisesRegex(ServiceError, "Orders lost")):
            acceptance.verify_persistence(tools, [{"workload": "db"}, {"workload": "redis"}], sleep=Mock())
        restart.assert_called_once()

    def test_failed_ownership_probe_still_restores_fixed(self):
        cluster, switch = Mock(spec=Cluster), Mock()
        cluster.get.return_value = {"items": [{"metadata": {"uid": "hpa"}}]}
        with self.assertRaisesRegex(ServiceError, "Concurrent"):
            acceptance.verify_ownership(
                cluster, "shop", switch=switch, reject_missing=Mock(side_effect=ControllerUnavailable("missing")),
                compete=lambda: False, live_mode=lambda: "hpa", check_write=Mock(),
            )
        self.assertEqual(switch.call_args_list, [call("fixed"), call("fixed"), call("hpa"), call("hpa"), call("fixed")])

    def test_restart_keeps_stop_failure_if_recovery_also_fails(self):
        tools = SimpleNamespace(check_lease=Mock())
        settings = Mock(cluster_config={"cluster": {"name": "lab"}, "nodes": [{"name": "node"}]})
        docker = Mock(side_effect=['[{"Config":{"Labels":{"io.x-k8s.kind.cluster":"lab"}}}]',
                                   ServiceError("stop failed"), ServiceError("start failed")])
        with (patch.object(acceptance, "_restart_snapshot"),
              self.assertRaisesRegex(ServiceError, "stop failed") as failure):
            acceptance.verify_restart(tools, settings, Mock(), docker=docker,
                                      validate_cluster=Mock(), metrics_available=Mock())
        self.assertEqual([item.args[0] for item in docker.call_args_list], ["inspect", "stop", "start"])
        self.assertIn("start failed", " ".join(failure.exception.__notes__))

    def test_restart_detects_replaced_volume(self):
        cluster = Mock(spec=Cluster)
        cluster.get.side_effect = [{"items": [{"metadata": {"uid": uid}}]} for uid in ("one", "two")]
        tools = SimpleNamespace(cluster=cluster, namespace="shop", check_lease=Mock())
        settings = Mock(cluster_config={"cluster": {"name": "lab"}, "nodes": [{"name": "node"}]},
                        control_plane={"reservationDeployment": "reserve"})
        catalog = SimpleNamespace(restore_volumes=[], business_services=[])
        docker = Mock(return_value='[{"Config":{"Labels":{"io.x-k8s.kind.cluster":"lab"}}}]')
        with (patch("cli.services.probes.catalog_fingerprint", return_value="products"),
              patch("cli.services.probes.data_counts", return_value={}),
              self.assertRaisesRegex(ServiceError, "PVC")):
            acceptance.verify_restart(tools, settings, catalog, docker=docker,
                                      validate_cluster=Mock(), metrics_available=Mock())
        self.assertEqual([item.args[0] for item in docker.call_args_list], ["inspect", "stop", "start"])

    def test_desktop_restart_starts_only_configured_nodes_and_preserves_snapshot(self):
        cluster = Mock(spec=Cluster)
        cluster.get.return_value = {"items": [{"metadata": {"uid": "pvc"}}]}
        tools = SimpleNamespace(cluster=cluster, namespace="shop")
        settings = Mock(cluster_config={"cluster": {"name": "lab"}, "nodes": [{"name": "cp"}, {"name": "w"}]},
                        control_plane={"reservationDeployment": "reserve"})
        catalog = SimpleNamespace(restore_volumes=[], business_services=[])
        docker = Mock(return_value="cp running\nw exited\nother exited\n")
        before = {"fixture": {"customer": "c"}, "shoppingOrderId": "id", "fingerprint": "products",
                  "counts": {"orders": 1}, "pvc": {"pvc"}}
        with (patch("cli.services.probes.catalog_fingerprint", return_value="products"),
              patch("cli.services.probes.data_counts", return_value={"orders": 1}),
              patch("cli.services.probes.assert_seed") as verify_seed):
            result = acceptance.verify_desktop_restart(
                tools, settings, catalog, before, run=Mock(), docker=docker, validate_cluster=Mock(),
                metrics_available=Mock(), correct_budget=lambda: "log\ncorrected\n",
            )
        docker.assert_called_with("start", "w", timeout=120)
        self.assertEqual(result["budgetCorrection"], "corrected")
        self.assertEqual(result["pvcUids"], ["pvc"])
        verify_seed.assert_called_once_with(tools, before["fixture"])


if __name__ == "__main__":
    unittest.main()
