"""独立只读核验必须与部署采用同一套最终条件。"""
import json
import unittest
from unittest.mock import Mock, patch

from lib.config import sha256_bytes
from cli.services import OWNER, ServiceError, rollout
from cli.services.manifests import Bundle, DeploymentSpec
from . import baseline, execution
from .modes import Control, autoscaler


class VerifyDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock(operation_timeout_seconds=0)
        image = {"name": "autoscaler", "image": "retail-course/controller:tag", "ports": [{"containerPort": 8080}]}
        self.controller = {"metadata": {"labels": OWNER},
                           "spec": {"replicas": 1, "template": {"spec": {"containers": [image]}}},
                           "status": {"replicas": 1, "readyReplicas": 1}}
        self.pod = {"metadata": {"uid": "controller-1", "name": "controller-1"},
                    "spec": {"nodeName": "worker", "containers": [dict(image)]},
                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                               "containerStatuses": [{"name": "autoscaler", "imageID": "digest"}]}}
        self.cluster.workload_pods.return_value = [self.pod]
        self.cluster.get_optional.side_effect = lambda kind, *args: (
            self.controller if kind == "deployment" else {"metadata": {"name": "shop"}})
        self.config = {"config.json": "{}"}
        self.recorded = {"phase": "ready", "mode": "autoscaler", "manifestSha256": "manifest",
                         "controllerConfigSha256": sha256_bytes(b"{}"),
                         "controllerImageDigest": "digest"}
        self.info = {"lastCycle": {"ok": True}, "lastSuccessAt": "now",
                     "configSha256": self.recorded["controllerConfigSha256"]}
        self.cluster.get_raw.side_effect = lambda path: self.info if path.endswith("/status") else {"ok": True}

        def get(kind, *args, **kwargs):
            if args:
                if kind == "configmap":
                    self.assertEqual(args[0], "controller-config")
                    return {"metadata": {"labels": OWNER}, "data": self.config}
                return self.controller
            return {"items": []}

        self.cluster.get.side_effect = get
        self.tools = Mock()
        self.tools.docker_run.return_value = json.dumps({"images": [{"id": "digest", "repoTags": [image["image"]]}]})
        control = Control(self.cluster, "shop", {"controlNamespace": "lab", "controllerDeployment": "controller"},
                          [], lambda mode: {"replicas": {}}, Mock(), Mock(), self.tools)
        catalog = Mock(deployment_count=0, statefulset_count=0, workload_names=set(),
                       restore_volumes=[], business_services=[])
        self.ops = rollout.Rollout(control, catalog, validate_cluster=Mock(), ensure_namespace=Mock(),
                                   ensure_table=Mock(), snapshot=Mock(), read_state=Mock(return_value=self.recorded),
                                   record_phase=Mock(), locked=[])

    def test_reused_deployment_and_independent_check_apply_same_final_gate(self):
        identity = {key: value for key, value in self.recorded.items() if key != "phase"}
        image = {"name": "autoscaler", "localRef": "retail-course/controller:tag", "configDigest": "digest"}
        bundle = Bundle([{"data": self.config}, self.controller], image, identity)
        spec = DeploymentSpec([], bundle.objects, identity, {}, [], bundle)
        plan = rollout.plan_deployment(spec, rollout.read_current(self.ops))
        with patch.object(execution, "setup_lab"), patch.object(autoscaler, "check"):
            applied = rollout.apply_deployment(plan, ops=self.ops)
            self.assertEqual(applied.verification, rollout.verify_deployment(self.ops))
            self.ops.record_phase.reset_mock()
            self.ops.control.save.reset_mock()
            # 即使期望副本数仍为 1 且模式为 autoscaler，缺少控制器 Pod 也应导致核验失败。
            self.cluster.workload_pods.return_value = []
            with self.assertRaisesRegex(ServiceError, "single active"):
                rollout.apply_deployment(plan, ops=self.ops)
            with self.assertRaisesRegex(ServiceError, "single active"):
                rollout.verify_deployment(self.ops)
            self.ops.record_phase.assert_not_called()
            self.assertNotIn("verify-result", [c.args[0] for c in self.ops.control.save.call_args_list])

    def test_independent_convergence_wait_does_not_require_a_lease(self):
        self.cluster.operation_timeout_seconds = 15
        with patch.object(baseline.time, "sleep") as wait, patch.object(
            baseline, "_verify_once", side_effect=[baseline.RolloutPending(), {"mode": "autoscaler", "passed": True}]
        ):
            self.assertTrue(rollout.verify_deployment(self.ops)["passed"])
        wait.assert_called_once()
        self.ops.control.check_lease.assert_not_called()

    def test_missing_extra_or_terminating_controller_never_passes(self):
        for pods in ([], [self.pod, self.pod],
                     [{**self.pod, "metadata": {**self.pod["metadata"], "deletionTimestamp": "now"}}]):
            self.cluster.workload_pods.return_value = pods
            with self.subTest(pods=len(pods)), self.assertRaises(ServiceError):
                rollout.verify_deployment(self.ops)

    def test_healthy_controller_uses_deployed_identity_without_mutation(self):
        self.assertTrue(rollout.verify_deployment(self.ops)["passed"])
        self.ops.read_state.assert_called_once()
        self.cluster.apply.assert_not_called()
        self.ops.record_phase.assert_not_called()
        self.tools.kind_load.assert_not_called()
        self.tools.docker_run.assert_called_once_with("exec", "worker", "crictl", "images", "-o", "json")

    def test_incomplete_or_mismatched_record_is_rejected(self):
        for identity in ({}, {"mode": "fixed"}, {"phase": "switching"}, {"controllerConfigSha256": None},
                         {"controllerImageDigest": "other"}):
            self.ops.read_state.return_value = {**self.recorded, **identity} if identity else {}
            with self.subTest(identity=identity), self.assertRaises(ServiceError):
                rollout.verify_deployment(self.ops)

    def test_rejects_unhealthy_controller_or_runtime_drift(self):
        for obj, key, value in ((self.info, "lastCycle", {"ok": False}), (self.info, "configSha256", "wrong"),
                                (self.config, "config.json", "changed"),
                                (self.pod["status"]["containerStatuses"][0], "imageID", "other"),
                                (self.pod["status"], "conditions", []),
                                (self.controller["metadata"], "labels", {}),
                                (self.controller["status"], "replicas", 2)):
            previous = obj[key]
            obj[key] = value
            with self.subTest(key=key), self.assertRaises(ServiceError):
                rollout.verify_deployment(self.ops)
            obj[key] = previous
