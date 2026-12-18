"""用 CLI 与夹具替身验证场景的成功依据、锁边界和失败收尾。"""
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, call, patch

from . import probes, scenarios


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock(namespace="shop")
        self.env.settings.targets = ["catalog", "carts"]
        self.env.settings.control_ns = "control"
        self.env.settings.control_plane = {"reservationDeployment": "reserve"}
        self.env.settings.cluster_config = {"cluster": {"name": "lab"}, "nodes": [{"name": "node"}]}
        self.env.settings.params.return_value = {"replicas": {"catalog": 1, "carts": 1}, "minReplicas": 1}
        self.env.cluster.base_args.return_value = ["kubectl"]
        self.env.cluster.wait_for.side_effect = lambda label, predicate, **kw: self.assertTrue(predicate())
        self.env.tools.cluster = self.env.cluster
        self.env.tools.namespace = self.env.namespace
        self.held = False
        self.mode = "fixed"
        self.replicas = {"catalog": 1, "carts": 1, "checkout": 1}
        self.env.cli.side_effect = self.cli
        self.env.mutation.side_effect = self.mutation
        self.env.check_lease.side_effect = lambda: self.assertTrue(self.held)
        self.env.reject_missing.return_value = {"error": {"message": "missing controller"}}
        self.enterContext(patch.object(scenarios.time, "sleep"))
        self.fixture = {"customer": "c", "cart": [1], "checkout": {"item": 1}}
        self.seed = self.enterContext(patch.object(probes, "seed", return_value=self.fixture))

    @contextmanager
    def mutation(self, mode="fixed"):
        self.assertFalse(self.held)
        self.assertEqual(mode, self.mode)
        self.held = True
        try:
            yield
        finally:
            self.held = False

    def cli(self, command, *args):
        self.assertFalse(self.held, f"CLI invoked using fixture lock: {command}")
        if command == "deploy":
            self.mode, = args
            return {"mode": self.mode, "verification": {"passed": True}}
        if command == "check":
            self.assertEqual(args, ())
            return {"command": "check", "passed": True}
        if command == "status":
            self.assertEqual(args, ())
            return {
                "mode": self.mode, "budget": {"passed": True, "memoryMi": 30},
                "recordedState": {"mode": self.mode, "phase": "ready", "controllerConfigSha256": "cfg",
                                  "controllerImageDigest": "digest"},
                "controller": {"pods": ["pod"] if self.mode == "autoscaler" else [],
                               "healthy": True, "ready": 1, "configSha256": "cfg"},
                "replicas": {k: {"desired": n, "ready": n} for k, n in self.replicas.items()}, "hpas": [],
            }
        if command == "scale":
            self.replicas[args[1]] = int(args[3])
            return {}
        if command == "restore":
            return {"mode": "fixed", "dataCounts": {"orders": 0, "cartItems": 0, "checkoutKeys": 0}}
        self.fail(f"Unexpected CLI call: {command}")

    def deployments(self):
        return [c.args[1] for c in self.env.cli.call_args_list if c.args[0] == "deploy"]


class PlatformChecks(ScenarioTest):
    def test_budget_check_includes_report_and_pending_evidence(self):
        probe = {"quotaRejection": "exceeded quota", "pendingPodUid": "p", "pendingCpuRequestMilli": 701}

        def probe_budget(*args, check_write, on_pending):
            check_write()
            on_pending({"metadata": {"uid": "p"}})
            return probe

        with patch.object(probes, "probe_budget", side_effect=probe_budget):
            result = scenarios.run_case(self.env, "budget")
        self.assertEqual(result, {"passed": True, "budget": {"passed": True, "memoryMi": 30}, **probe})
        self.env.save.assert_called_once_with("budget-pending", {"metadata": {"uid": "p"}})

    def test_failed_ownership_probe_still_restores_fixed(self):
        self.env.compete.side_effect = RuntimeError("Concurrent deployment succeeded")
        with (patch.object(probes, "object_uids", return_value={"a", "b"}),
              self.assertRaisesRegex(RuntimeError, "Concurrent")):
            scenarios.run_case(self.env, "ownership")
        self.assertEqual(self.deployments(), ["fixed", "fixed", "hpa", "hpa", "fixed"])
        self.env.reject_missing.assert_called_once_with()

    def test_same_identity_hpa_redeployment_must_keep_uids(self):
        with (patch.object(probes, "object_uids", side_effect=[{"a", "b"}, {"c", "d"}]),
              self.assertRaisesRegex(AssertionError, "replaced HPA")):
            scenarios.run_case(self.env, "ownership")
        self.env.reject_missing.assert_not_called()
        self.assertEqual(self.mode, "fixed")

    def test_cleanup_does_not_replace_another_controller(self):
        def drift():
            self.mode = "autoscaler"
            raise RuntimeError("ownership changed")

        self.env.compete.side_effect = drift
        with (patch.object(probes, "object_uids", return_value={"a", "b"}),
              self.assertRaisesRegex(RuntimeError, "ownership changed") as failed):
            scenarios.run_case(self.env, "ownership")
        self.assertIn("Expected stable hpa", str(failed.exception.__notes__))
        self.assertEqual(self.deployments(), ["fixed", "fixed", "hpa", "hpa"])

    def test_restore_is_explicit_and_runs_twice(self):
        self.assertTrue(scenarios.run_case(self.env, "restore")["passed"])
        self.assertEqual(self.env.cli.call_args_list, [call("restore"), call("restore")])

    def test_restore_detects_incomplete_second_result(self):
        self.env.cli.side_effect = [self.cli("restore"), {"mode": "fixed", "dataCounts": {"orders": 1}}]
        with self.assertRaisesRegex(AssertionError, "idempotent"):
            scenarios.run_case(self.env, "restore")

    def test_persistence_stops_after_lost_order(self):
        self.env.catalog.restore_volumes = [{"workload": "db"}, {"workload": "redis"}]
        with (patch.object(probes.retail, "smoke", return_value={"createdOrderId": "order"}),
              patch.object(probes.retail, "order_ids", side_effect=[{"order"}, set()]),
              patch.object(probes, "assert_seed"), patch.object(probes, "restart_backend") as restart,
              self.assertRaisesRegex(RuntimeError, "Orders lost")):
            scenarios.run_case(self.env, "persistence")
        restart.assert_called_once()

    def test_shared_check_restores_in_reverse_order_even_on_read_failure(self):
        self.replicas["carts"] = 3
        with (patch.object(probes, "ready_pair", return_value=[{"status": {"podIP": "127.0.0.1"}}]),
              patch.object(probes, "service_http", return_value=[]),
              self.assertRaisesRegex(AssertionError, "Cross-replica")):
            scenarios.run_case(self.env, "shared")
        self.assertEqual([c for c in self.env.cli.call_args_list if c.args[0] == "scale"], [
            call("scale", "--service", service, "--replicas", str(count))
            for service, count in (("catalog", 2), ("carts", 2), ("checkout", 2),
                                   ("checkout", 1), ("carts", 3), ("catalog", 1))
        ])
        self.env.cli.assert_any_call("check")

    def test_shared_check_stops_after_lease_loss_even_during_cleanup(self):
        def lose_lease(command, *args):
            if command == "scale":
                self.env.ensure_writable.side_effect = RuntimeError("lease lost")
            return self.cli(command, *args)

        self.env.cli.side_effect = lose_lease
        with self.assertRaisesRegex(RuntimeError, "lease lost"):
            scenarios.run_case(self.env, "shared")
        self.assertEqual(self.env.cli.call_args_list, [
            call("status"), call("scale", "--service", "catalog", "--replicas", "2"),
        ])

    def test_shared_checks_state_and_service_traffic_separately(self):
        pods = [{"status": {"podIP": ip}, "spec": {"nodeName": uid}, "metadata": {"name": uid, "uid": uid}}
                for uid, ip in (("one", "10.1.1.1"), ("two", "10.1.1.2"))]
        with (patch.object(probes, "ready_pair", return_value=pods),
              patch.object(probes, "service_http", side_effect=[[1], [1], {"item": 1}, {"item": 1}, []]),
              patch.object(probes, "metrics_count", side_effect=[(n, "raw") for n in [1, 2, 3, 4] * 2]),
              patch.object(probes, "burst") as burst):
            result = scenarios.run_case(self.env, "shared")
        self.assertEqual(len(result["sharedState"]), 4)
        self.assertEqual([r["businessRequests"] for r in result["serviceTraffic"]], [2] * 4)
        self.assertEqual(burst.call_args_list, [
            call(self.env.tools, "http://catalog/catalog/products"),
            call(self.env.tools, "http://carts/carts/c/items"),
        ])
        self.env.cluster.scale.assert_not_called()


class HpaTest(ScenarioTest):
    def setUp(self):
        super().setUp()
        self.rows = [{"ready": n, "actual": n, "desired": n, "hpa": None if i == 0 else {}}
                     for i, n in enumerate((1, 2, 1))]
        self.enterContext(patch.object(probes, "hpa_snapshot", side_effect=self.rows))
        self.outputs = {"b0": 'log\n{"completed": 1}', "b1": '{"completed": 2}'}
        self.env.run_load.side_effect = self.load

    def load(self, label, args, tick):
        self.assertTrue(self.held)
        service, phase = label.split("-")
        self.assertIn("http://carts/carts/c/items" if service == "carts" else "http://catalog/catalog/products",
                      args[-1])
        tick()
        return 0, self.outputs[phase]

    def test_complete_hpa_timeline_and_cleanup(self):
        result = scenarios.run_case(self.env, "hpa-carts")
        self.assertEqual(result["maxReady"], 2)
        self.assertEqual(result["hpaLoad"], {"completed": 2})
        self.assertEqual([row["phase"] for row in result["timeline"]], ["B0", "B1-load", "B1-idle"])
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_no_baseline_requests_prevents_switch(self):
        self.outputs["b0"] = '{"completed": 0}'
        with self.assertRaisesRegex(AssertionError, "No real B0"):
            scenarios.run_case(self.env, "hpa-carts")
        self.env.cli.assert_not_called()

    def test_bad_b1_output_still_restores_fixed(self):
        self.outputs["b1"] = "not JSON"
        with self.assertRaisesRegex(AssertionError, "Invalid B1"):
            scenarios.run_case(self.env, "hpa-carts")
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_no_expansion_fails_before_downscale(self):
        self.rows[1]["ready"] = 1
        with self.assertRaisesRegex(AssertionError, "expansion"):
            scenarios.run_case(self.env, "hpa-carts")
        self.env.cluster.wait_for.assert_not_called()
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_preexisting_extra_replica_does_not_prove_hpa_expansion(self):
        self.replicas["carts"] = 2
        with self.assertRaisesRegex(AssertionError, "expansion"):
            scenarios.run_case(self.env, "hpa-carts")
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_downscale_timeout_preserves_original_failure(self):
        self.env.cluster.wait_for.side_effect = TimeoutError("no downscale")
        with self.assertRaisesRegex(TimeoutError, "no downscale"):
            scenarios.run_case(self.env, "hpa-carts")
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_lost_lease_stops_writes(self):
        def lost():
            if self.mode == "hpa":
                self.env.ensure_writable.side_effect = RuntimeError("lost")
                raise RuntimeError("lost")

        self.env.check_lease.side_effect = lost
        with self.assertRaisesRegex(RuntimeError, "lost"):
            scenarios.run_case(self.env, "hpa-carts")
        self.assertEqual(self.deployments(), ["hpa"])
        self.env.run_load.assert_called_once()

    def test_hpa_start_failure_still_restores_fixed(self):
        def start(label, args, tick):
            if label == "catalog-b1":
                raise OSError("launch failed")
            return self.load(label, args, tick)

        self.env.run_load.side_effect = start
        with self.assertRaisesRegex(OSError, "launch failed"):
            scenarios.run_case(self.env, "hpa-catalog")
        self.assertEqual(self.deployments(), ["hpa", "fixed"])

    def test_restore_failure_does_not_mask_hpa_failure(self):
        def deploy(command, *args):
            if command == "deploy" and args == ("fixed",):
                raise RuntimeError("restore failed")
            return self.cli(command, *args)

        self.env.cli.side_effect = deploy
        self.rows[1]["ready"] = 1
        with self.assertRaisesRegex(AssertionError, "expansion") as failed:
            scenarios.run_case(self.env, "hpa-catalog")
        self.assertIn("restore failed", str(failed.exception.__notes__))


class AutoscalerTest(ScenarioTest):
    def test_autoscaler_check_rejects_manual_scale_then_restores_fixed_without_data_reset(self):
        result = scenarios.run_case(self.env, "autoscaler")
        self.env.reject_scale.assert_called_once_with("catalog", 1)
        self.assertTrue(result["scaleRejected"] and result["reservationRestored"])
        self.assertEqual(self.deployments(), ["autoscaler", "fixed"])
        self.assertNotIn(call("restore"), self.env.cli.call_args_list)
        self.assertEqual(self.env.cluster.wait_workload.call_args_list, [
            call("deployment", "reserve", namespace="control", replicas=n) for n in (0, 1)
        ])

    def test_lost_lease_prevents_switch_in_finally(self):
        def lose_lease(*args, **kwargs):
            self.env.ensure_writable.side_effect = RuntimeError("lease lost")
            raise RuntimeError("lease lost")

        self.env.cluster.wait_workload.side_effect = lose_lease
        with self.assertRaisesRegex(RuntimeError, "lease lost"):
            scenarios.run_case(self.env, "autoscaler")
        self.assertEqual(self.deployments(), ["autoscaler"])
        self.env.reject_scale.assert_not_called()

    def test_unrelated_failure_is_not_a_scale_rejection(self):
        self.env.reject_scale.side_effect = RuntimeError("different refusal")
        with self.assertRaisesRegex(RuntimeError, "different refusal"):
            scenarios.run_case(self.env, "autoscaler")
        self.assertEqual(self.deployments(), ["autoscaler", "fixed"])


class RecoveryTest(ScenarioTest):
    def setUp(self):
        super().setUp()
        self.containers = '[{"Config":{"Labels":{"io.x-k8s.kind.cluster":"lab"}}}]'
        self.env.docker_run.return_value = self.containers
        self.snapshot = {"fingerprint": "products", "counts": {"orders": 1}, "pvc": {"pvc"}}
        self.capture = self.enterContext(patch.object(probes, "restart_snapshot", return_value=self.snapshot))

    def test_restart_keeps_stop_failure_if_recovery_also_fails(self):
        self.env.docker_run.side_effect = [self.containers, RuntimeError("stop failed"), RuntimeError("start failed")]
        with self.assertRaisesRegex(RuntimeError, "stop failed") as failure:
            scenarios.run_case(self.env, "restart")
        self.assertEqual([item.args[0] for item in self.env.docker_run.call_args_list], ["inspect", "stop", "start"])
        self.assertIn("start failed", " ".join(failure.exception.__notes__))

    def test_restart_detects_replaced_volume(self):
        self.capture.side_effect = [self.snapshot, {**self.snapshot, "pvc": {"other"}}]
        with self.assertRaisesRegex(AssertionError, "PVC"):
            scenarios.run_case(self.env, "restart")
        self.assertEqual([item.args[0] for item in self.env.docker_run.call_args_list], ["inspect", "stop", "start"])

    def test_foreign_cluster_stops_before_restart(self):
        self.env.docker_run.return_value = self.containers.replace("lab", "another")
        with self.assertRaisesRegex(AssertionError, "ownership"):
            scenarios.run_case(self.env, "restart")
        self.env.docker_run.assert_called_once()

    def test_desktop_restart_starts_only_configured_nodes_and_preserves_snapshot(self):
        self.env.settings.cluster_config["nodes"] = [{"name": "cp"}, {"name": "w"}]
        self.env.docker_run.return_value = "cp running\nw exited\nother exited\n"
        self.env.correct_budget.return_value = "log\ncorrected\n"

        def run(*args, **kwargs):
            self.assertFalse(self.held)

        self.env.run_logged.side_effect = run
        with (patch.object(probes.retail, "smoke", return_value={"createdOrderId": "id"}),
              patch.object(probes.retail, "order_ids", return_value={"id"}),
              patch.object(probes, "nodes_ready", return_value=True),
              patch.object(probes, "assert_seed") as verify_seed):
            result = scenarios.run_case(self.env, "restart-desktop")
        self.env.docker_run.assert_called_with("start", "w", timeout=120)
        self.assertEqual(result["budgetCorrection"], "corrected")
        self.assertEqual(result["pvcUids"], ["pvc"])
        verify_seed.assert_called_once_with(self.env.tools, self.fixture)
