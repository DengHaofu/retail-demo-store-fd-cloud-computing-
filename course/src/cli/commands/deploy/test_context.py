"""DeployContext 使用共享 Session，并保留部署证据与锁的离线验证。"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cli.services import OWNER, images, rollout
from cli.services.settings import ProjectSettings
from cli.services.test_manifest import catalog_items, workload
from lib.config import ConfigError
from lib.kubernetes import Cluster

from . import DeployContext, DeploymentError, deploy, probes, status


class DeployContextTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("cli.commands.deploy.REPO_ROOT", self.root))
        settings = ProjectSettings()
        settings.local = {"evidenceDir": str(self.root / "runs")}
        settings.cluster_config["workspace"]["stateDir"] = str(self.root)
        settings.kubeconfig_path.parent.mkdir()
        settings.kubeconfig_path.touch()
        settings.retail["overlay"] = str(self.root)  # 无轻量 namespace，部署必须从渲染结果派生。
        self.settings = settings
        self.projects = self.enterContext(patch("cli.services.runtime.ProjectSettings", return_value=settings))
        self.clients = self.enterContext(patch("cli.services.runtime.Cluster", wraps=Cluster))
        self.run_tool = self.enterContext(patch("subprocess.run"))

    def test_incomplete_deployment_config_fails_before_client_or_evidence(self):
        del self.settings.control_plane["leaseName"]
        with self.assertRaisesRegex(ConfigError, "leaseName"):
            DeployContext("deploy")
        self.clients.assert_not_called()
        self.run_tool.assert_not_called()
        self.assertFalse((self.root / "runs").exists())

    def test_context_reuses_session_and_traces_one_render(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout=json.dumps({
            "kind": "List", "items": catalog_items()}))
        env = DeployContext("deploy", self.settings.config_path)
        self.assertIs(env.settings, env.session.settings)
        self.assertIs(env.cluster, env.session.cluster)
        self.assertEqual(env.namespace, "retail-dev")
        self.assertEqual(env.business_services, ["catalog"])
        self.projects.assert_called_once_with(self.settings.config_path)
        self.clients.assert_called_once()
        self.assertEqual(self.run_tool.call_count, 2)  # kustomize + 客户端 dry-run
        self.assertEqual(len(list(env.evidence.glob("*-kubectl.log"))), 2)

    def test_invalid_render_is_reported_with_evidence(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout='{"kind":"List","items":[]}')
        with self.assertRaisesRegex(DeploymentError, "empty manifest") as caught:
            status.run()
        result = self.root / caught.exception.evidence / "result.json"
        failure = json.loads(result.read_text(encoding="utf-8"))
        self.assertFalse(failure["passed"])
        self.assertEqual(failure["error"], str(caught.exception))

    def test_mutation_acquires_lease_and_saves_state_through_session(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout=json.dumps({
            "kind": "List", "items": catalog_items()}))
        env = DeployContext("deploy")
        with (patch("cli.services.guard.OperationLock") as lock,
              patch.object(env.session.cluster, "get_optional", return_value=None),
              patch.object(env.session.cluster, "apply") as apply):
            with env.mutation():
                lock.return_value.acquire.assert_called_once()
                state = env.state("switching", mode="hpa")
            lock.return_value.release.assert_called_once()
        obj, = apply.call_args.args[0]
        self.assertEqual(json.loads(obj["data"]["state"]), state)
        self.assertEqual(state["phase"], "switching")

    def test_install_switch_and_reuse_through_one_session(self):
        """使用真实参数、清单、计划与模式驱动，通过内存集群检查交接和复用。"""
        env = DeployContext("deploy")
        cluster = env.session.cluster = Mock(spec=Cluster, operation_timeout_seconds=0)
        items = catalog_items() + [workload("Deployment", "carts", "service")]
        cluster.render_kustomize.return_value = copy.deepcopy(items)
        cluster.workload_pods.return_value = []
        cluster.apiservice.return_value = {"status": {"conditions": [{"type": "Available", "status": "True"}]}}
        cluster.pod_metrics.return_value = {"items": []}
        resources = {("namespace", env.control_ns): {"metadata": {"labels": OWNER}}}
        kinds = {"HorizontalPodAutoscaler": "hpa", "Deployment": "deployment", "StatefulSet": "statefulset"}

        def apply(objects, *, dry_run=False):
            if dry_run:
                return
            for obj in copy.deepcopy(objects):
                kind = kinds.get(obj["kind"], obj["kind"].lower())
                if kind in ("deployment", "statefulset"):
                    obj["metadata"]["generation"] = 1
                    replicas = obj["spec"]["replicas"]
                    obj["status"] = dict(observedGeneration=1, replicas=replicas, readyReplicas=replicas)
                if kind == "hpa":
                    obj["status"] = {"desiredReplicas": 1}
                resources[kind, obj["metadata"]["name"]] = obj

        def get(kind, **kwargs):
            if kind == "pvc":
                return {"items": [{"status": {"phase": "Bound"}}] * 2}
            if kind == "pods":
                pod = {"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                       "metadata": {"namespace": env.namespace}}
                return {"items": [pod] * len(env.workloads)}
            return {"items": [obj for (key, _), obj in resources.items() if key == kind]}

        cluster.get.side_effect = get
        cluster.get_optional.side_effect = lambda kind, name, *args: resources.get((kind, name))
        cluster.create.side_effect = lambda obj: apply([obj])
        cluster.apply.side_effect = apply
        prepared = {"images": [{"name": img["name"], "sourceRef": img["image"],
                                "pullRef": img["image"].rsplit(":", 1)[0] + "@sha256:" + "a" * 64,
                                "localRef": img["image"] + "-locked"} for img in env.container_images]}
        nodes = [{"metadata": {"name": "worker"}, "status": {"allocatable": {"cpu": "8", "memory": "8Gi"}}}]
        with (patch("cli.services.guard.OperationLock"), patch.object(env, "validate_cluster", return_value=nodes),
              patch.object(images, "prepare_images", return_value=prepared),
              patch.object(images, "verify_running_images"), patch.object(probes, "ensure_dynamodb_table"),
              patch.object(rollout, "setup_lab"), patch.object(rollout, "set_reservation"),
              patch.object(status, "snapshot", side_effect=lambda _: {"recordedState": env.state()}),
              patch.object(status, "budget_snapshot", return_value={})):
            fixed = deploy._run(env, mode="fixed", smoke=False)
            self.assertEqual(fixed["verification"]["mode"], "fixed")
            hpa = deploy._run(env, mode="hpa", smoke=False)
            self.assertEqual(hpa["verification"]["hpaCount"], len(env.targets))
            self.assertEqual(fixed["digest"], hpa["digest"])
            self.assertNotEqual(fixed["manifestSha256"], hpa["manifestSha256"])
            after = json.loads((env.evidence / "mode-after.json").read_text(encoding="utf-8"))
            self.assertEqual(after["recordedState"]["manifestSha256"], hpa["manifestSha256"])
            cluster.apply.reset_mock()
            cluster.scale.reset_mock()
            again = deploy._run(env, mode="hpa", smoke=False)
            self.assertEqual(again["manifestSha256"], hpa["manifestSha256"])
            cluster.scale.assert_not_called()
            self.assertEqual([obj["kind"] for call in cluster.apply.call_args_list for obj in call.args[0]],
                             ["ConfigMap"])
        self.assertEqual(env.catalog().items, items)
        cluster.render_kustomize.assert_called_once()
        self.run_tool.assert_not_called()
