"""验证部署命令如何复用会话、管理操作锁和保存证据。"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from cli.services import OWNER, ControllerUnavailable, ScaleRejected, images, probes, state
from cli.services.rollout import execution
from cli.services.shared import guard
from cli.services.shared.settings import ProjectSettings
from cli.services.test_manifest import catalog_items, workload
from lib.config import ConfigError
from lib.kubernetes import Cluster

from . import DeployContext, DeploymentError, command_run, deploy, status, workloads


class DeployContextTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch("cli.commands.deploy.context.REPO_ROOT", self.root))
        settings = ProjectSettings()
        settings.local = {"evidenceDir": str(self.root / "runs")}
        settings.cluster_config["workspace"]["stateDir"] = str(self.root)
        settings.kubeconfig_path.parent.mkdir()
        settings.kubeconfig_path.touch()
        settings.retail["overlay"] = str(self.root)  # 临时目录没有命名空间配置，部署命令必须从渲染结果中读取命名空间。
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
        self.assertEqual(env.catalog().business_services, ["catalog"])
        self.projects.assert_called_once_with(self.settings.config_path)
        self.clients.assert_called_once()
        self.assertEqual(self.run_tool.call_count, 2)  # 分别调用 kubectl 渲染清单和执行客户端试运行。
        self.assertEqual(len(list(env.evidence.glob("*-kubectl.log"))), 2)

    def test_invalid_render_is_reported_with_evidence(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout='{"kind":"List","items":[]}')
        with self.assertRaisesRegex(DeploymentError, "empty manifest") as caught:
            status.status()
        result = self.root / caught.exception.evidence / "result.json"
        failure = json.loads(result.read_text(encoding="utf-8"))
        self.assertFalse(failure["passed"])
        self.assertEqual(failure["error"], str(caught.exception))

    def test_lease_conflict_has_machine_readable_evidence_without_changing_error(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout=json.dumps({
            "kind": "List", "items": catalog_items()}))
        with (patch("cli.services.shared.guard.OperationLock.acquire", side_effect=guard.LeaseBusy("occupied")),
              patch("cli.services.images.check_image_store"),
              self.assertRaisesRegex(guard.LeaseBusy, "occupied") as caught):
            deploy.run()
        folder = self.root / caught.exception.evidence
        self.assertEqual(json.loads((folder / "lease-busy.json").read_text())["reason"], "lease_busy")
        self.assertEqual(json.loads((folder / "result.json").read_text())["error"], "occupied")

    def test_mutation_acquires_lease_and_saves_state_through_session(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout=json.dumps({
            "kind": "List", "items": catalog_items()}))
        env = DeployContext("deploy")
        with (patch("cli.services.shared.guard.OperationLock") as lock,
              patch.object(env.session.cluster, "get_optional", return_value=None),
              patch.object(env.session.cluster, "apply") as apply):
            with env.mutation():
                lock.return_value.acquire.assert_called_once()
                state = env.state("switching", mode="hpa")
            lock.return_value.release.assert_called_once()
        obj, = apply.call_args.args[0]
        self.assertEqual(json.loads(obj["data"]["state"]), state)
        self.assertEqual(state["phase"], "switching")

    def test_missing_controller_rejection_does_not_mutate_session_or_cluster(self):
        from cli.services import rollout

        self.settings.control_plane["controller"] = {}
        env = DeployContext("deploy")
        cluster = env.session.cluster = Mock(spec=Cluster)
        cluster.render_kustomize.return_value = catalog_items()
        before = copy.deepcopy(env.settings.control_plane)
        with (patch.object(rollout, "read_current", return_value=rollout.Current("hpa", {})),
              patch("cli.services.images.prepare._prepare_retail") as prepare,
              patch.object(rollout, "apply_deployment") as apply,
              self.assertRaises(ControllerUnavailable)):
            deploy._apply(env, "autoscaler")
        self.assertEqual(env.settings.control_plane, before)
        prepare.assert_not_called()
        apply.assert_not_called()
        cluster.apply.assert_not_called()
        cluster.scale.assert_not_called()
        self.run_tool.assert_not_called()

    def test_rejections_keep_the_original_error_and_exclude_unrelated_failures(self):
        for command, error, reason in (
            ("deploy", guard.LeaseLost("expired"), "lease_lost"),
            ("deploy", ControllerUnavailable("missing"), "controller_unavailable"),
            ("scale", ScaleRejected("conflict"), "scale_rejected"),
            ("scale", DeploymentError("conflict"), None),
        ):
            with (self.subTest(command=command, reason=reason),
                  patch.object(images, "check_image_store"),
                  self.assertRaises(type(error)) as caught):
                command_run(command, Mock(side_effect=error))
            self.assertIs(caught.exception, error)
            path = self.root / caught.exception.evidence / "rejection.json"
            if reason:
                self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"reason": reason})
            else:
                self.assertFalse(path.exists())

    def test_lease_loss_takes_priority_over_expected_rejection_but_keeps_the_first_error(self):
        self.run_tool.return_value = Mock(returncode=0, stderr="", stdout=json.dumps({
            "kind": "List", "items": catalog_items()}))
        first = ScaleRejected("already under HPA")
        with (patch.object(images, "check_image_store"),
              patch.object(guard, "OperationLock") as lock,
              patch.object(workloads, "scale_service", side_effect=first),
              self.assertRaises(ScaleRejected) as caught):
            lock.return_value.check.side_effect = guard.LeaseLost("expired during cleanup")
            workloads.scale(service="catalog", replicas=1)
        self.assertIs(caught.exception, first)
        lock.return_value.release.assert_called_once()
        folder = self.root / first.evidence
        self.assertEqual(json.loads((folder / "rejection.json").read_text())["reason"], "lease_lost")
        self.assertEqual(json.loads((folder / "result.json").read_text())["error"], str(first))

    def test_install_switch_and_reuse_through_one_session(self):
        """在模拟集群上运行部署计划和模式驱动，验证同一会话内的安装、切换和复用。"""
        env = DeployContext("deploy")
        cluster = env.session.cluster = Mock(spec=Cluster, operation_timeout_seconds=0)
        items = catalog_items() + [workload("Deployment", "carts", "service")]
        cluster.render_kustomize.return_value = copy.deepcopy(items)
        cluster.workload_pods.return_value = []
        cluster.apiservice.return_value = {"status": {"conditions": [{"type": "Available", "status": "True"}]}}
        cluster.pod_metrics.return_value = {"items": []}
        resources = {("namespace", env.settings.control_ns): {"metadata": {"labels": OWNER}}}
        kinds = {"HorizontalPodAutoscaler": "hpa", "Deployment": "deployment", "StatefulSet": "statefulset"}

        def apply(objects, *, dry_run=False):
            if dry_run:
                return
            for obj in copy.deepcopy(objects):
                kind = kinds.get(obj["kind"], obj["kind"].lower())
                if kind in ("deployment", "statefulset"):
                    obj["metadata"]["generation"] = 1
                    # 模拟 apply 后保留现场副本，部署流程必须在核验前修正手动或 HPA 伸缩。
                    key = kind, obj["metadata"]["name"]
                    if key in resources:
                        obj["spec"]["replicas"] = resources[key]["spec"]["replicas"]
                    replicas = obj["spec"]["replicas"]
                    obj["status"] = dict(observedGeneration=1, replicas=replicas, readyReplicas=replicas)
                if kind == "hpa":
                    obj["status"] = {"desiredReplicas": 1}
                resources[kind, obj["metadata"]["name"]] = obj

        def scale(kind, name, replicas, *, namespace):
            obj = resources[kind, name]
            obj["spec"]["replicas"] = replicas
            obj["status"].update(replicas=replicas, readyReplicas=replicas)

        def get(kind, name=None, **kwargs):
            if name:
                return resources[kind, name]
            if kind == "pvc":
                return {"items": [{"status": {"phase": "Bound"}}] * 2}
            if kind == "pods":
                pod = {"status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                       "metadata": {"namespace": env.namespace}}
                return {"items": [pod] * len(env.catalog().workloads)}
            return {"items": [obj for (key, _), obj in resources.items() if key == kind]}

        cluster.get.side_effect = get
        cluster.get_optional.side_effect = lambda kind, name, *args: resources.get((kind, name))
        cluster.create.side_effect = lambda obj: apply([obj])
        cluster.apply.side_effect = apply
        cluster.scale.side_effect = scale
        cluster.wait_workload.side_effect = lambda kind, name, **kwargs: resources[kind, name]
        cluster.delete.side_effect = lambda kind, name, **kwargs: resources.pop((kind, name))
        prepared = {"images": [{"name": img["name"], "sourceRef": img["image"],
                                "pullRef": img["image"].rsplit(":", 1)[0] + "@sha256:" + "a" * 64,
                                "localRef": img["image"] + "-locked"} for img in env.catalog().container_images]}
        nodes = [{"metadata": {"name": "worker"}, "status": {"allocatable": {"cpu": "8", "memory": "8Gi"}}}]
        with (patch("cli.services.shared.guard.OperationLock"), patch.object(env, "validate_cluster", return_value=nodes),
              patch.object(images, "prepare_images", return_value=prepared),
              patch.object(images, "verify_running_images"), patch.object(probes, "ensure_dynamodb_table"),
              patch.object(execution, "setup_lab"), patch.object(execution, "set_reservation"),
              patch.object(state, "diagnostic_snapshot", side_effect=lambda *_: {"recordedState": env.state()}),
              patch.object(status, "budget_snapshot", return_value={"passed": True})):
            fixed = deploy._run(env, mode="fixed", smoke=False)
            self.assertEqual(fixed["verification"]["mode"], "fixed")
            cluster.scale.assert_not_called()
            count = env.settings.params("fixed")["replicas"]["carts"]
            with env.mutation():
                scaled = workloads.scale_service(env, "carts", count + 1)
            self.assertEqual(scaled["ready"], count + 1)
            cluster.scale.reset_mock()
            deploy._run(env, mode="fixed", smoke=False)
            cluster.scale.assert_called_once_with("deployment", "carts", count, namespace=env.namespace)
            cluster.scale.reset_mock()
            hpa = deploy._run(env, mode="hpa", smoke=False)
            cluster.scale.assert_not_called()
            self.assertEqual(hpa["verification"]["hpaCount"], len(env.settings.targets))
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
            scale("deployment", "carts", count + 1, namespace=env.namespace)
            restored = deploy._run(env, mode="fixed", smoke=False)
            cluster.scale.assert_called_once_with("deployment", "carts", count, namespace=env.namespace)
            self.assertEqual(restored["verification"]["mode"], "fixed")
            self.assertEqual(restored["verification"]["hpaCount"], 0)
        self.assertEqual(env.catalog().items, items)
        cluster.render_kustomize.assert_called_once()
        self.run_tool.assert_not_called()
