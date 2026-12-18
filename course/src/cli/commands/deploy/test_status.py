"""用只读集群替身验证 status 的命令契约和失败证据。"""
import contextlib
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cli.__main__ import main
from cli.services import ServiceError
from cli.services.shared.settings import ProjectSettings
from lib.kubernetes import Cluster, KubernetesError

from . import DeployContext


class StatusCommandTests(unittest.TestCase):
    def setUp(self):
        self.env = Mock(spec=DeployContext, namespace="store", settings=ProjectSettings())
        self.enterContext(patch("cli.commands.deploy.context.DeployContext", return_value=self.env))
        self.env.state.return_value = {"mode": "fixed", "phase": "ready", "version": "recorded"}
        self.env.evidence_rel.return_value = "course/.evidence/mock"
        self.env.catalog.return_value = SimpleNamespace(
            namespace="store", business_services=["carts"], workload_names={"carts"},
            quota={"metadata": {"name": "quota"}}, restore_volumes=[{"claim": "db-data"}], container_images=[],
        )
        self.env.settings.targets = ["carts"]
        self.evidence = {}
        self.env.save.side_effect = self.evidence.__setitem__
        self.cluster = self.env.cluster = Mock(spec_set=Cluster)
        self.cluster.apiservice.return_value = {"status": {"conditions": [{"type": "Available", "status": "True"}]}}
        self.cluster.pod_metrics.return_value = {"items": []}
        self.cluster.workload_pods.return_value = [{"metadata": {"name": "p1"}}]
        self.objects = {
            "namespace": {"metadata": {"name": "store"}},
            "endpoints": {"subsets": [{"addresses": [{"ip": "10.0.0.1"}]}]},
            "deployments": {"items": [{"metadata": {"name": "carts"}, "spec": {"replicas": 2},
                                       "status": {"replicas": 2, "readyReplicas": 2}}]},
            "statefulsets": {"items": []}, "hpa": {"items": []},
            "pvc": {"items": [{"metadata": {"name": "db-data"}, "status": {"phase": "Bound"}}]},
            "resourcequota": {"spec": {"hard": {"requests.cpu": "1", "requests.memory": "1Gi"}}},
        }
        self.cluster.get.side_effect = lambda kind, *a, **kw: self.objects[kind]
        self.cluster.get_optional.side_effect = lambda kind, *a, **kw: self.objects.get(kind)
        self.cluster.read_resources.return_value = {
            "nodes": [{"metadata": {"name": "worker"}, "status": {"allocatable": {"cpu": "4", "memory": "4Gi"}}}],
            "pods": [], "nodeResources": [],
        }

    def run_command(self, command, expected=0):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            code = main([command])
        result = json.loads(out.getvalue())
        self.assertEqual(code, expected, result)
        self.assertEqual(result["command"], command)
        self.assertEqual(result["ok"], expected == 0)
        if expected:
            self.assertEqual(result["error"]["evidence"], self.env.evidence_rel())
        return result

    def tearDown(self):
        for method in ("mutation", "ensure_namespace", "docker_run", "run_logged", "check_lease", "forward"):
            getattr(self.env, method).assert_not_called()
        for call in self.env.state.call_args_list:
            self.assertEqual((call.args, call.kwargs), ((), {}))
        for name, _, _ in self.cluster.method_calls:
            self.assertIn(name, {"get", "get_optional", "apiservice", "pod_metrics", "workload_pods", "read_resources"})

    def test_missing_namespace_is_diagnostic_but_not_ready(self):
        del self.objects["namespace"]
        current = self.run_command("status")
        self.assertEqual(current["mode"], "missing")
        self.assertIsNone(current["budget"])
        self.assertNotIn("checks", current)
        self.env.validate_cluster.assert_not_called()
        self.run_command("check", expected=1)
        self.assertFalse(self.evidence["checks"]["ownership"]["passed"])
        self.env.state.assert_not_called()
        self.cluster.read_resources.assert_not_called()

    def test_success_returns_snapshot_and_checks_without_repeating_observations(self):
        result = self.run_command("check")
        self.assertEqual(result["mode"], "fixed")
        self.assertEqual(result["version"], "recorded")
        self.assertTrue(result["passed"])
        self.assertEqual(result["checks"], self.evidence["checks"])
        self.assertIn("warning", result["checks"]["metrics"])
        self.assertTrue(result["metricsApiInstalled"])
        self.assertEqual(result["replicas"]["carts"]["ready"], 2)
        self.assertEqual(self.cluster.pod_metrics.call_count, 3)  # 控制区、系统、业务各一次
        self.env.state.assert_called_once_with()
        self.cluster.read_resources.assert_called_once()

    def test_over_budget_reports_numbers_and_only_fails_in_check_mode(self):
        self.objects["resourcequota"]["spec"]["hard"]["requests.cpu"] = "5"
        current = self.run_command("status")
        self.assertFalse(current["budget"]["passed"])
        self.assertEqual(current["budget"]["businessQuota"]["requests.cpu"], "5")
        self.env.validate_cluster.assert_not_called()
        self.assertNotIn("checks", self.evidence)
        self.run_command("check", expected=1)
        self.assertIn("cpu", self.evidence["checks"]["budget"]["reason"])
        self.assertEqual(self.evidence["snapshot"]["mode"], "fixed")

    def test_unreadable_metrics_are_distinct_from_absent_and_required_by_hpa(self):
        self.cluster.apiservice.return_value = None
        fixed = self.run_command("check")
        self.assertIs(fixed["metricsApiInstalled"], False)
        self.assertNotIn("metricsApiError", fixed)
        self.cluster.apiservice.side_effect = KubernetesError("Metrics API lookup failed")
        fixed = self.run_command("check")
        self.assertIsNone(fixed["metricsApiInstalled"])
        self.assertEqual(fixed["metricsApiError"], "Metrics API lookup failed")
        self.assertEqual(fixed["checks"]["metrics"]["warning"], fixed["metricsApiError"])
        self.env.state.return_value["mode"] = "hpa"
        self.objects["hpa"]["items"] = [{
            "metadata": {"name": "carts-cpu"}, "spec": {"scaleTargetRef": {"name": "carts"}},
            "status": {"desiredReplicas": 2, "conditions": [
                {"type": name, "status": "True"} for name in ("ScalingActive", "AbleToScale")]}
        }]
        self.run_command("check", expected=1)
        checks = self.evidence["checks"]
        self.assertTrue(checks["controller"]["passed"])
        self.assertEqual(checks["metrics"], {"passed": False, "reason": fixed["metricsApiError"]})

    def test_read_failures_keep_snapshot_and_independent_checks(self):
        self.env.validate_cluster.side_effect = ServiceError("node not ready")
        self.cluster.read_resources.side_effect = TimeoutError("budget timeout")
        self.objects["endpoints"] = {"subsets": []}
        self.objects["pvc"]["items"][0]["metadata"]["deletionTimestamp"] = "now"
        result = self.run_command("check", expected=1)
        self.assertEqual(result["error"]["code"], "runtime")
        checks = self.evidence["checks"]
        self.assertEqual(checks["cluster"]["reason"], "node not ready")
        self.assertEqual(checks["budget"]["reason"], "budget timeout")
        self.assertIn("terminating", checks["storage"]["reason"])
        self.assertFalse(checks["endpoints"]["passed"])
        self.assertTrue(checks["workloads"]["passed"])
        self.env.save_result.assert_called_once()
        self.assertIn("recordedState", self.evidence["snapshot"])

    def test_snapshot_failure_has_a_separate_check_record(self):
        self.cluster.get.side_effect = TimeoutError("snapshot timeout")
        self.run_command("check", expected=1)
        self.assertEqual(self.evidence["checks"]["snapshot"], {"passed": False, "reason": "snapshot timeout"})


if __name__ == "__main__":
    unittest.main()
