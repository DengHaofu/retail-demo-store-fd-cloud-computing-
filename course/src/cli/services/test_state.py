"""离线验证平台状态查询、部署身份匹配和资源预算。"""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from cli.services import ServiceError, state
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
        self.cluster.read_resources.assert_called_once_with(namespace="store", deployments=["carts"])
        self.assertEqual(report["businessQuota"], self.quota)
        self.assertEqual(report["controlReserved"], self.settings.control_plane["controlRequests"])
        self.assertEqual([pod["name"] for pod in report["categories"]["targets"]], ["carts"])
        self.assertEqual([pod["name"] for pod in report["categories"]["control"]], ["reserve"])
        self.assertEqual(report["controlUsage"]["samples"], [])

    def test_effective_other_requests_consume_budget_and_diagnostics_survive_failure(self):
        self.quota["requests.cpu"] = "1501m"
        observed = []
        with self.assertRaisesRegex(ServiceError, "Shared cpu budget"):
            state.read_budget(self.cluster, self.settings, self.catalog, on_resources=observed.append)
        self.assertEqual(observed, [self.resources])


if __name__ == "__main__":
    unittest.main()
