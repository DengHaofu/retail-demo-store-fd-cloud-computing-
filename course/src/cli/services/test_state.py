"""离线验证平台状态查询、部署身份匹配和资源预算。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from cli.services import state
from lib.kubernetes import Cluster


class PlatformSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.settings = SimpleNamespace(controller="controller", control_ns="control", targets=["carts"])
        self.cluster = Mock(spec_set=Cluster)
        self.cluster.pod_metrics.return_value = {"items": []}
        self.cluster.apiservice.return_value = {}

    def test_missing_namespace_needs_no_controller_or_deployment_record(self):
        self.cluster.get_optional.return_value = None
        result = state.read_status(self.cluster, self.settings, "store")
        self.assertEqual(result["mode"], "missing")
        self.assertIsNone(result["controller"])
        self.assertEqual(result["replicas"], {})
        self.assertNotIn("recordedState", result)
        self.cluster.get.assert_not_called()
        self.cluster.workload_pods.assert_not_called()

    def test_mode_and_details_use_the_same_resources(self):
        self.cluster.get_optional.side_effect = [{"metadata": {}}, {"spec": {"replicas": 1}}]
        self.cluster.workload_pods.return_value = [{"metadata": {"uid": "pod-1"}}]
        self.cluster.get.side_effect = [
            {"items": [{"metadata": {"name": "carts"}, "spec": {"replicas": 2}, "status": {"readyReplicas": 1}}]},
            {"items": []},
            {"items": [{"metadata": {"name": "hpa"}, "spec": {"scaleTargetRef": {"name": "carts"}}}]},
        ]
        self.cluster.pod_metrics.side_effect = [TimeoutError("no metrics"), {"items": []}]
        result = state.read_status(self.cluster, self.settings, "store")
        self.assertEqual(result["mode"], "CONFLICT")
        self.assertEqual(result["controller"]["pods"], ["pod-1"])
        self.assertEqual(result["hpas"][0]["target"], "carts")
        self.assertEqual(result["replicas"]["carts"], {"desired": 2, "actual": 0, "ready": 1})
        self.assertEqual(result["controlUsage"]["unavailable"], [{"namespace": "control", "error": "no metrics"}])
        self.cluster.apply.assert_not_called()
        self.cluster.scale.assert_not_called()

    def test_terminating_controller_keeps_diagnostics_even_when_http_probes_pass(self):
        controller = {"spec": {"replicas": 1}, "status": {"replicas": 1, "readyReplicas": 1}}
        pod = {"metadata": {"name": "b2", "uid": "u", "deletionTimestamp": "now"},
               "spec": {"containers": [{"image": "local", "ports": [{"containerPort": 80}]}]},
               "status": {"containerStatuses": [{"imageID": "digest"}],
                          "conditions": [{"type": "Ready", "status": "True"}]}}
        self.cluster.get_raw.side_effect = [{"configSha256": "cfg", "lastSuccessAt": "now", "lastCycle": {"ok": True}},
                                            {"ok": True}, {"ok": True}]
        info = state.controller_snapshot(self.cluster, "control", controller, [pod])
        self.assertFalse(info["healthy"])
        self.assertEqual(info["imageID"], "digest")
        self.assertEqual(info["configSha256"], "cfg")

    def test_only_matching_recorded_identity_can_be_published(self):
        recorded = {"mode": "hpa", "version": "old-checkout", "digest": "stored",
                    "paramsSha256": "p", "manifestSha256": "m", "phase": "ready"}
        for mode in ("missing", "CONFLICT", "fixed", "switch-failed", "restore-failed"):
            self.assertEqual(state.deployment_identity(mode, recorded), {})
        self.assertEqual(state.deployment_identity("hpa", recorded),
                         {"version": "old-checkout", "digest": "stored",
                          "paramsSha256": "p", "manifestSha256": "m"})
        self.assertEqual(state.deployment_identity("fixed", {}), {})

    def test_deployment_failure_phase_is_preserved(self):
        for phase in ('restoring', 'restore-failed', 'switch-failed'):
            self.assertEqual(state.status_mode("fixed", {"phase": phase}), phase)
            self.assertEqual(state.status_mode("hpa", {"phase": phase}), "hpa")

    def test_operation_phase_only_overrides_fixed_diagnostics(self):
        for phase in ("restoring", "restore-failed", "switch-failed"):
            self.assertEqual(state.status_mode("fixed", {"phase": phase}), phase)
            for mode in ("hpa", "autoscaler", "CONFLICT", "missing"):
                self.assertEqual(state.status_mode(mode, {"phase": phase}), mode)


class ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.catalog = SimpleNamespace(workload_names={"carts", "db"}, business_services=["carts"],
                                       restore_volumes=[{"claim": "db-data"}])
        self.snapshot = {
            "mode": "fixed", "recordedState": {"phase": "ready", "mode": "fixed"},
            "replicas": {"carts": {"desired": 2, "actual": 2, "ready": 2},
                         "db": {"desired": 1, "actual": 1, "ready": 1}},
            "metricsApiInstalled": True,
        }
        self.facts = {"nodes_ready": True, "claims": {"db-data": "Bound"}, "endpoints": {"carts": 2},
                      "targets": ["carts"], "metrics_available": True, "budget": {"passed": True}, "errors": {}}

    def checks(self, **overrides):
        return state.check_status(self.snapshot, self.catalog, **{**self.facts, **overrides})

    def test_legal_manual_scale_does_not_require_fixed_baseline(self):
        checks = self.checks(metrics_available=False)
        self.assertTrue(all(row["passed"] for row in checks.values()))
        self.assertIn("warning", checks["metrics"])

    def test_stopped_zero_replicas_and_missing_workloads_are_not_ready(self):
        self.snapshot["recordedState"]["phase"] = "stopped"
        self.snapshot["replicas"] = {"carts": {"desired": 0, "actual": 0, "ready": 0}}
        result = self.checks()
        self.assertIn("stopped", result["ownership"]["reason"])
        self.assertIn("carts", result["workloads"]["reason"])
        self.assertIn("db missing", result["workloads"]["reason"])
        self.assertIn("warning", result["metrics"])

    def test_conflict_and_failed_stale_or_missing_record_are_not_ready(self):
        for mode, recorded in (("CONFLICT", {"phase": "ready", "mode": "CONFLICT"}),
                               ("fixed", {}), ("fixed", {"phase": "ready", "mode": "hpa"}),
                               *(("fixed", {"mode": "fixed", "phase": phase}) for phase in
                                 ("switching", "switch-failed", "restoring", "restore-failed"))):
            with self.subTest(mode=mode, recorded=recorded):
                self.snapshot.update(mode=mode, recordedState=recorded)
                self.assertFalse(self.checks()["ownership"]["passed"])

    def test_independent_failures_and_missing_vs_empty_endpoints(self):
        self.snapshot["replicas"]["db"]["ready"] = 0
        result = self.checks(nodes_ready=False, claims={}, endpoints={"carts": None},
                             budget={"passed": False, "reason": "over budget"})
        for key in ("cluster", "workloads", "storage", "endpoints", "budget"):
            self.assertFalse(result[key]["passed"])
        self.assertIn("missing", result["endpoints"]["reason"])
        self.assertIn("no ready addresses", self.checks(endpoints={"carts": 0})["endpoints"]["reason"])
        self.assertIn("Pending", self.checks(claims={"db-data": "Pending"})["storage"]["reason"])

    def test_hpa_needs_metrics_and_both_positive_conditions(self):
        self.snapshot.update(mode="hpa", recordedState={"phase": "ready", "mode": "hpa"})
        hpa = {"name": "carts-cpu", "desired": 2,
               "conditions": [{"type": k, "status": "True"} for k in ("AbleToScale", "ScalingActive")]}
        self.snapshot["hpas"] = [hpa]
        self.assertTrue(self.checks()["controller"]["passed"])
        self.assertFalse(self.checks(metrics_available=False)["metrics"]["passed"])
        for conditions in ([], hpa["conditions"][:1], hpa["conditions"][1:],
                           [hpa["conditions"][0], {"type": "ScalingActive", "status": "False"}]):
            self.snapshot["hpas"] = [{**hpa, "conditions": conditions}]
            self.assertFalse(self.checks()["controller"]["passed"])

    def test_b2_needs_single_healthy_instance_matching_configuration_and_metrics(self):
        recorded = {"phase": "ready", "mode": "autoscaler", "controllerConfigSha256": "cfg"}
        controller = {"desired": 1, "actual": 1, "ready": 1, "healthy": True, "pods": ["a"],
                      "lastSuccessAt": "now", "configSha256": "cfg"}
        self.snapshot.update(mode="autoscaler", controller=controller, recordedState=recorded)
        self.assertTrue(self.checks()["controller"]["passed"])
        self.assertFalse(self.checks(metrics_available=False)["metrics"]["passed"])
        for change in ({"actual": 2}, {"pods": ["a", "b"]}, {"healthy": False}, {"lastSuccessAt": None},
                       {"configSha256": "other"}):
            with self.subTest(change=change):
                self.snapshot["controller"] = {**controller, **change}
                self.assertFalse(self.checks()["controller"]["passed"])


def _resource_pod(name, namespace, cpu, *, node="worker", phase="Running"):
    labels = {"app.kubernetes.io/name": name, "app.kubernetes.io/component": "service"}
    return {"metadata": {"name": name, "uid": name, "namespace": namespace, "labels": labels},
            "spec": {"nodeName": node, "containers": [{"resources": {"requests": {"cpu": cpu}}}]},
            "status": {"phase": phase}}


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock(spec_set=Cluster)
        self.cluster.pod_metrics.return_value = {"items": []}
        self.quota = {"requests.cpu": "1500m", "requests.memory": "1Gi"}
        self.cluster.get.return_value = {"spec": {"hard": self.quota}}
        self.settings = SimpleNamespace(
            control_ns="control", targets=["carts"], params=lambda mode: {},
            control_plane={"controlRequests": {"cpu": "200m", "memory": "256Mi"}},
        )
        self.catalog = SimpleNamespace(namespace="store", business_services=["carts"],
                                       quota={"metadata": {"name": "quota"}})
        self.resources = {
            "nodeResources": [],
            "nodes": [{"metadata": {"name": "worker"}, "status": {"allocatable": {"cpu": "2", "memory": "2Gi"}}}],
            "pods": [_resource_pod("carts", "store", "500m"),
                     _resource_pod("reserve", "control", "200m"),
                     _resource_pod("system", "kube-system", "300m"),
                     _resource_pod("terminated", "other", "1", phase="Succeeded"),
                     _resource_pod("elsewhere", "kube-system", "1", node="control-plane")],
        }
        self.cluster.read_resources.return_value = self.resources

    def test_control_reservation_and_business_quota_are_counted_once(self):
        report = state.read_budget(self.cluster, self.settings, self.catalog)
        self.assertTrue(report["passed"])
        self.cluster.read_resources.assert_called_once_with(namespace="store", deployments=["carts"])
        self.assertEqual(report["businessQuota"], self.quota)
        self.assertEqual(report["controlReserved"], self.settings.control_plane["controlRequests"])
        self.assertEqual([pod["name"] for pod in report["categories"]["targets"]], ["carts"])
        self.assertEqual([pod["name"] for pod in report["categories"]["control"]], ["reserve"])
        self.assertEqual(report["controlUsage"]["samples"], [])

    def test_effective_other_requests_consume_budget_and_diagnostics_survive_failure(self):
        self.quota["requests.cpu"] = "1501m"
        observed = []
        self.quota["requests.memory"] = "2Gi"
        report = state.read_budget(self.cluster, self.settings, self.catalog, on_resources=observed.append)
        self.assertFalse(report["passed"])
        self.assertIn("Shared cpu budget", report["reason"])
        self.assertIn("Shared memory budget", report["reason"])
        self.assertEqual(report["businessQuota"], self.quota)
        self.assertEqual(observed, [self.resources])


if __name__ == "__main__":
    unittest.main()
