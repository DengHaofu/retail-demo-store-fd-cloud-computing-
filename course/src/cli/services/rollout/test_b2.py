"""离线验证平台与 B2 控制器之间的配置、镜像、权限和资源预算约定。"""
import json
import unittest
from unittest.mock import MagicMock, patch

from cli.services.shared.settings import ProjectSettings
from lib.config import ConfigError, sha256_bytes

from cli.services import ServiceError as DeploymentError, state
from cli.services.manifests import controller_config, render_manifest
from .modes import autoscaler


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.settings = ProjectSettings()
        self.env = MagicMock(targets=self.settings.targets, namespace="test-store",
                             control_ns="control", controller="controller",
                             control_plane=self.settings.control_plane)
        self.params = self.settings.params("autoscaler")
        self.env.params.side_effect = lambda mode: self.params if mode == "autoscaler" else self.settings.params(mode)

    def test_invalid_b2_file_does_not_break_baseline_reports(self):
        self.env.params.side_effect = [{"reservationReplicas": 1}, {"minReplicas": 1}, ConfigError("bad JSON")]
        report = state.reported_parameters(self.env.params)
        self.assertEqual(report["fixed"]["reservationReplicas"], 1)
        self.assertEqual(report["hpa"]["minReplicas"], 1)
        self.assertEqual(report["autoscaler"]["unavailable"], "bad JSON")

    def test_invalid_input(self):
        for change in (lambda p: p.pop("dryRun"), lambda p: p.update(namespace="wrong"),
                       lambda p: p.update(reservationReplicas=1),
                       lambda p: p["policy"]["services"].pop(),
                       lambda p: p["policy"]["services"][0].update(maxReplicas=8),
                       lambda p: p["policy"]["services"][1].update(name="catalog")):
            params = self.settings.params("autoscaler")
            change(params)
            with self.assertRaises((DeploymentError, ConfigError)):
                controller_config(self.env, params)

    def identity(self, digest="image", label="a"):
        container = {"name": "autoscaler", "livenessProbe": {"httpGet": {"path": "/healthz", "port": "http"}},
                     "readinessProbe": {"httpGet": {"path": "/readyz", "port": "http"}},
                     "command": ["python", "-B", "-m", "autoscaler.main"], "imagePullPolicy": "Never",
                     "args": ["start", "--config", "/etc/autoscaler/config.json"],
                     "volumeMounts": [{"name": "config", "mountPath": "/etc/autoscaler", "readOnly": True}]}
        pod = {"containers": [container], "terminationGracePeriodSeconds": 60, "automountServiceAccountToken": True,
               "volumes": [{"configMap": {}}]}
        self.env.cluster.render_manifest.return_value = [{
            "kind": "Deployment", "metadata": {"labels": {"label": label}},
            "spec": {"replicas": 1, "strategy": {"type": "Recreate"}, "template": {"metadata": {}, "spec": pod}}}]
        images = {"images": [], "controller": {"localRef": "tag", "configDigest": digest}}
        catalog = MagicMock(items=[], workload_names=set())
        spec = render_manifest("autoscaler", images, catalog=catalog, control=self.env, version="v1")
        self.env.b2 = spec.b2
        identity, objects = spec.identity, spec.mode_objects
        text = objects[0]["data"]["config.json"]
        self.assertEqual(json.loads(text)["namespace"], self.env.namespace)
        self.assertNotIn("reservationReplicas", json.loads(text))
        self.assertEqual(identity["controllerConfigSha256"], sha256_bytes(text.encode()))
        self.assertEqual(container["resources"]["requests"], self.env.control_plane["controlRequests"])
        return identity

    def test_render_delegates_exact_config_and_image_to_images(self):
        with patch("cli.services.images.validate_controller_config") as validate:
            self.identity()
            bundle = self.env.b2
            validate.assert_called_once_with(self.env.tools, bundle.image, bundle.objects[0]["data"]["config.json"])
            self.env.tools.docker_run.assert_not_called()

    def test_missing_controller_fails_with_delivery_message(self):
        self.env.control_plane = {**self.env.control_plane, "controller": None}
        with self.assertRaisesRegex(DeploymentError, "not been delivered"):
            self.identity()
        self.env.cluster.render_manifest.assert_not_called()

    def test_separate_controller_identity(self):
        original = self.identity()
        self.assertNotEqual(self.identity(label="b")["manifestSha256"], original["manifestSha256"])
        image = self.identity(digest="other")
        self.assertEqual(image["digest"], original["digest"])
        self.assertNotEqual(image["manifestSha256"], original["manifestSha256"])
        self.assertNotEqual(image["controllerImageDigest"], original["controllerImageDigest"])
        self.params["policy"]["tolerance"] += 0.01
        changed = self.identity()
        for key in ("paramsSha256", "controllerConfigSha256", "manifestSha256"):
            self.assertNotEqual(changed[key], original[key])

    def test_rejects_extra_write_grants(self):
        rule = {"apiGroups": ["apps"], "resources": ["deployments/scale"], "verbs": ["patch"]}
        for names in ([], ["catalog"], ["catalog", "carts", "orders"]):
            rule["resourceNames"] = names
            self.env.cluster.run.return_value = json.dumps({"status": {"resourceRules": [rule]}})
            with self.subTest(names=names), self.assertRaises(DeploymentError):
                autoscaler.check_access(self.env)

    def test_budget_mismatch(self):
        self.identity()
        self.env.cluster.get_optional.return_value = None
        self.env.cluster.get.return_value = {"spec": {"hard": {"requests.cpu": "100m"}}}
        with self.assertRaisesRegex(DeploymentError, "budget mismatch"):
            autoscaler.check(self.env)
        self.env.cluster.apply.assert_not_called()

    def test_unreachable_pod_keeps_diagnostics(self):
        self.env.cluster.get_raw.side_effect = TimeoutError("unreachable")
        pod = {"metadata": {"uid": "live", "name": "pod"}, "status": {"containerStatuses": [{"imageID": "id"}]},
               "spec": {"containers": [{"image": "ref", "ports": [{"containerPort": 8080}]}]}}
        state = autoscaler.snapshot(self.env, {"spec": {"replicas": 1}}, [pod])
        self.assertFalse(state["healthy"])
        self.assertEqual(state["pods"], ["live"])
        self.assertIn("unreachable", state["error"])
