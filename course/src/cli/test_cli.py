"""离线验证 CLI 命令分派、输出格式、退出码和模块间的依赖关系。"""

import ast
import contextlib
import io
import json
import tempfile
import unittest
from importlib.util import resolve_name
from pathlib import Path
from unittest import mock

from lib.config import ConfigError

from cli import output
from cli.__main__ import build_parser, main
from cli.commands.deploy import deploy, status, workloads as workload_commands
from cli.commands.load import runner
from cli.commands.observe import sampler
from cli.commands.query import handlers as query
from cli.services import images, manifests, rollout, workloads


class CliContractTest(unittest.TestCase):
    """验证命令行参数、JSON 输出和退出码符合 CLI 约定。"""

    def run_cli(self, *argv: str) -> tuple[int, str]:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            code = main(argv)
        return code, stdout.getvalue()

    def mock_commands(self):
        """替换所有命令，防止分派错误时误操作集群。"""
        commands = {
            "deploy": (deploy, "run"), "status": (status, "status"), "check": (status, "check"),
            "stop": (workload_commands, "stop"), "restore": (workload_commands, "restore"),
            "scale": (workload_commands, "scale"),
            "query services": (query, "services"), "query pods": (query, "pods"), "events": (query, "events"),
            "observe": (sampler, "run"), "load run": (runner, "run"),
        }
        return {
            name: self.enterContext(mock.patch.object(module, function, autospec=True))
            for name, (module, function) in commands.items()
        }

    def test_dispatch_and_runtime_error_contract(self):
        handlers = self.mock_commands()
        for name, handler in handlers.items():
            handler.side_effect = RuntimeError(f"模拟失败 {name}")

        dirs = [Path("a"), Path("b")]
        cases = (
            ("deploy", "", dict(mode="fixed", smoke=False)),
            ("deploy", "--smoke", dict(mode="fixed", smoke=True)),
            ("deploy", "fixed", dict(mode="fixed", smoke=False)),
            ("deploy", "hpa --smoke", dict(mode="hpa", smoke=True)),
            ("deploy", "autoscaler", dict(mode="autoscaler", smoke=False)),
            ("status", "", {}),
            ("check", "", {}),
            ("stop", "", {}),
            ("restore", "", {}),
            ("scale", "--service carts --replicas 0", dict(service="carts", replicas=0)),
            ("scale", "--replicas 2 --service catalog", dict(service="catalog", replicas=2)),
            ("query services", "", dict(records_dirs=[])),
            ("query services", "--records-dir a --records-dir b", dict(records_dirs=dirs)),
            ("query pods", "--service carts", dict(service="carts")),
            ("events", "", dict(since=None, service=None, records_dirs=[])),
            ("events", "--since 10m --service carts --records-dir a --records-dir b",
             dict(since="10m", service="carts", records_dirs=dirs)),
            ("observe", "--records-dir a", dict(records_dir=Path("a"), duration=None)),
            ("observe", "--duration 30 --records-dir a", dict(records_dir=Path("a"), duration=30)),
            ("load run", "--plan p.json --records-dir a", dict(plan=Path("p.json"), records_dir=Path("a"))),
        )
        for command, args, expected in cases:
            with self.subTest(command=command, args=args):
                handlers[command].reset_mock()
                code, stdout = self.run_cli(*command.split(), *args.split())
                handlers[command].assert_called_once_with(**expected)
                self.assertEqual(code, 1)
                self.assertEqual(json.loads(stdout), {
                    "schemaVersion": 1, "command": command, "ok": False,
                    "error": {"code": "runtime", "stage": command, "message": f"模拟失败 {command}"},
                })

    def test_invalid_syntax_exits_usage(self):
        parser = build_parser()
        for line in (
            "", "unknown", "deploy B0", "deploy other", "deploy --mode hpa", "deploy hpa fixed",
            "status --checks", "check --checks budget", "check --check", "stop --force", "restore --smoke",
            "scale", "scale --service carts",
            "scale --replicas 2", "scale --service carts --replicas abc", "query", "query pods",
            "query events", "query services --records-dir", "events --since", "observe",
            "observe --records-dir a --duration abc", "load", "load run --plan p.json",
            "load run --records-dir a",
        ):
            with self.subTest(argv=line), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    parser.parse_args(line.split())
                self.assertEqual(caught.exception.code, 2)

    def test_removed_status_options_explain_both_replacements_before_creating_session(self):
        with mock.patch("cli.commands.deploy.context.DeployContext") as context:
            for args in ("--check", "--checks", "--checks budget", "--check --checks shared,persistence",
                         "--checks=autoscaler", "--check --checks restart-desktop"):
                with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()) as err:
                    with self.assertRaises(SystemExit) as caught:
                        main(["status", *args.split()])
                    self.assertEqual(caught.exception.code, 2)
                    self.assertIn("python -m cli check", err.getvalue())
                    self.assertIn("integration.runner --cases", err.getvalue())
            context.assert_not_called()

    def test_help_separates_status_and_check(self):
        for name in ("status", "check"):
            with self.subTest(command=name), contextlib.redirect_stdout(io.StringIO()) as stream:
                with self.assertRaises(SystemExit) as caught:
                    main([name, "--help"])
                self.assertEqual(caught.exception.code, 0)
                self.assertNotIn("--check", stream.getvalue())
                if name == "check":
                    self.assertIn("只读", stream.getvalue())
                    self.assertIn("未就绪", stream.getvalue())
                else:
                    self.assertIn("python -m cli check", stream.getvalue())

    def mock_environment(self):
        env = self.enterContext(mock.patch("cli.commands.deploy.context.DeployContext")).return_value
        env.docker_run.return_value = '[["driver-type","io.containerd.snapshotter.v1"]]'
        env.evidence_rel.return_value = "course/.evidence/test"
        env.state.return_value = {}
        return env

    def test_deploy_identity_survives_cli_serialization(self):
        """验证 deploy 的 JSON 输出保留商城和控制器各自的身份字段，以及实验所需的预算信息。"""
        self.mock_environment()
        identity = {
            "mode": "autoscaler", "version": "v1", "digest": "sha256:app",
            "paramsSha256": "params", "manifestSha256": "manifest",
            "controllerConfigSha256": "config", "controllerImageDigest": "sha256:controller",
        }
        budget = {"passed": True, "businessQuota": {}, "controlReserved": {}, "nodeResources": []}
        result = rollout.DeploymentResult(identity=identity, verification={"mode": "autoscaler"})
        with (
            mock.patch.object(images, "prepare_images", return_value={"images": []}),
            mock.patch.object(manifests, "render_manifest"),
            mock.patch.object(rollout, "read_current", return_value=rollout.Current("missing", {})),
            mock.patch.object(rollout, "apply_deployment", return_value=result),
            mock.patch.object(status, "budget_snapshot", return_value=budget),
        ):
            code, stdout = self.run_cli("deploy", "autoscaler")
        self.assertEqual(code, 0, stdout)
        payload = json.loads(stdout)
        self.assertEqual({key: payload[key] for key in identity}, identity)
        self.assertEqual(payload["budget"], budget)
        self.assertEqual((payload["schemaVersion"], payload["command"], payload["ok"]), (1, "deploy", True))

    def test_scale_trigger_survives_cli_serialization(self):
        """验证 scale 的 JSON 输出在顶层保留触发信息和 Pod UID，供连续性实验归档。"""
        self.mock_environment()
        scale_result = {
            "service": "carts", "from": 1, "to": 2, "ready": 2, "pods": ["uid1", "uid2"],
            "trigger": {"service": "carts", "from": 1, "to": 2, "at": "2026-12-01T00:00:00Z"},
        }
        with mock.patch.object(workloads, "scale_service", return_value=scale_result):
            code, stdout = self.run_cli("scale", "--service", "carts", "--replicas", "2")
        self.assertEqual(code, 0, stdout)
        payload = json.loads(stdout)
        self.assertEqual({key: payload[key] for key in scale_result}, scale_result)
        self.assertEqual((payload["schemaVersion"], payload["command"], payload["ok"]), (1, "scale", True))

    def test_query_uses_overlay_without_deployment_side_effects(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "kustomization.yaml").write_text("namespace: query-only\n", encoding="utf-8")
        with (mock.patch("cli.services.runtime.ProjectSettings") as projects,
              mock.patch("cli.services.runtime.Cluster") as clients,
              mock.patch("cli.services.shared.guard.OperationLock") as lock,
              mock.patch.object(Path, "mkdir") as mkdir):
            settings = projects.return_value
            settings.overlay = root
            settings.kubeconfig_path = root / "kubeconfig"
            settings.kubeconfig_path.touch()
            settings.cluster_config = {"timeouts": {}}
            settings.targets = ["carts"]
            cluster = clients.return_value
            cluster.get_optional.return_value = None
            cluster.pod_metrics.return_value = {"items": []}
            code, stdout = self.run_cli("query", "services")

        self.assertEqual(code, 0, stdout)
        payload = json.loads(stdout)
        self.assertEqual(payload["command"], "query services")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["namespace"], "query-only")
        projects.assert_called_once()
        clients.assert_called_once()
        cluster.pod_metrics.assert_called_once_with("query-only")
        settings.validate_deployment.assert_not_called()
        cluster.render_kustomize.assert_not_called()
        mkdir.assert_not_called()
        lock.assert_not_called()

    def test_commands_fail_runtime_without_cluster(self):
        """模拟配置加载失败，验证命令返回退出码 1 并报告 runtime 错误。

        让 ProjectSettings 直接抛出异常，避免测试依赖本机的 kubeconfig。
        """
        cases = (
            ("deploy", "hpa"),
            ("status",),
            ("check",),
            ("query", "services"),
            ("query", "pods", "--service", "carts"),
            ("events", "--since", "10m"),
            ("observe", "--records-dir", "x", "--duration", "10"),
        )
        with (mock.patch("cli.services.runtime.ProjectSettings",
                         side_effect=ConfigError("kubeconfig missing (test)")),
              mock.patch("subprocess.run", side_effect=AssertionError("unexpected command")),
              mock.patch.object(Path, "mkdir", side_effect=AssertionError("unexpected directory"))):
            for argv in cases:
                with self.subTest(argv=argv):
                    code, stdout = self.run_cli(*argv)
                    self.assertEqual(code, 1)
                    payload = json.loads(stdout)
                    self.assertEqual(payload["schemaVersion"], 1)
                    self.assertFalse(payload["ok"])
                    self.assertEqual(payload["error"]["code"], "runtime")
                    self.assertEqual(payload["error"]["message"], "kubeconfig missing (test)")

    def test_query_handlers_keep_command_labels_and_observation_time(self):
        for command, args, view in (
            ("query services", [], "query_services"),
            ("query pods", ["--service", "carts"], "query_pods"),
            ("events", ["--since", "10m"], "query_events"),
        ):
            with (self.subTest(command=command), mock.patch.object(query, "Session") as session,
                  mock.patch.object(query, "utc_now") as now,
                  mock.patch.object(query.views, view, return_value={"items": []}) as fetch):
                now.return_value.isoformat.return_value = "2026-12-18T00:00:00+00:00"
                code, stdout = self.run_cli(*command.split(), *args)
                session.assert_called_once_with()
                self.assertIs(fetch.call_args.args[0], session.return_value)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(stdout), {
                    "schemaVersion": 1, "command": command, "ok": True, "items": [],
                    "observedAt": "2026-12-18T00:00:00+00:00",
                })

    def test_events_bad_since_is_usage_error(self):
        """验证 events 将 --since 10d 视为用法错误，并返回退出码 2。"""
        with mock.patch.object(query, "Session") as session:
            code, stdout = self.run_cli("events", "--since", "10d")
            session.assert_not_called()
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")

    def test_observe_non_positive_duration_is_usage_error(self):
        """验证 observe 在时长为负数时返回退出码 2，且不创建记录目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "records"
            code, stdout = self.run_cli("observe", "--records-dir", str(target),
                                        "--duration", "-1")
            self.assertFalse(target.exists())
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")

    def test_load_run_with_missing_plan_is_usage_error(self):
        code, stdout = self.run_cli("load", "run", "--plan", "plans/definitely-missing.json",
                                    "--records-dir", "x")
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])

    def test_load_run_with_invalid_plan_is_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / "bad.json"
            plan.write_text('{"phases": []}', encoding="utf-8")
            code, stdout = self.run_cli("load", "run", "--plan", str(plan),
                                        "--records-dir", str(Path(tmp) / "records"))
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])

    def test_help_exits_success(self):
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(["--help"])
        self.assertEqual(caught.exception.code, 0)

    def test_deploy_help_lists_three_modes(self):
        with contextlib.redirect_stdout(io.StringIO()) as stream:
            with self.assertRaises(SystemExit):
                main(["deploy", "--help"])
        text = stream.getvalue()
        for mode in ("fixed", "hpa", "autoscaler"):
            self.assertIn(mode, text)


class LayerImportsTest(unittest.TestCase):
    def test_default_paths_still_resolve_from_course(self):
        from cli.services.shared.settings import COURSE_ROOT, REPO_ROOT, SRC_ROOT, ProjectSettings

        src = Path(__file__).resolve().parents[1]
        self.assertEqual(SRC_ROOT, src)
        self.assertEqual(COURSE_ROOT, src.parent)
        self.assertEqual(REPO_ROOT, src.parent.parent)
        self.assertEqual(ProjectSettings().config_path, src.parent / "deploy" / "index.json")

    def test_deploy_commands_leave_driver_and_manifest_details_to_services(self):
        root = Path(__file__).parent / "commands" / "deploy"
        for path in root.glob("*.py"):
            if path.name.startswith("test_"):
                continue
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                where = f"{path.name}:{getattr(node, 'lineno', 0)}"
                if isinstance(node, (ast.ImportFrom, ast.Import)):
                    for alias in node.names:
                        name = (getattr(node, "module", "") or "") + "." + alias.name
                        self.assertNotIn("rollout.modes", name, where)
                        self.assertFalse(name.endswith(".render_raw"), where)
                elif isinstance(node, ast.Attribute):
                    self.assertNotIn(node.attr, ("_control_plane", "kind_load"), where)
                    self.assertFalse(node.attr == "tools" and isinstance(node.value, ast.Attribute)
                                     and node.value.attr == "control", where)

    def test_src_packages_do_not_import_integration(self):
        root = Path(__file__).resolve().parents[1]
        for path in root.rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                if isinstance(node, ast.Import):
                    modules = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and not node.level:
                    modules = [node.module]
                else:
                    continue
                for module in modules:
                    self.assertNotEqual(module.split(".")[0], "integration",
                                        f"{path.relative_to(root)}:{node.lineno} imports {module}")

    def test_import_direction_and_command_isolation(self):
        """检查服务层的依赖方向、命令组之间的隔离，以及命令是否只导入服务的公共接口。"""
        root = Path(__file__).parent
        for layer in ("commands", "services"):
            for path in (root / layer).rglob("*.py"):
                if path.name.startswith("test_"):
                    continue
                package = ".".join(path.parent.relative_to(root.parent).parts)
                for node in ast.walk(ast.parse(path.read_text(encoding="utf-8-sig"))):
                    if isinstance(node, ast.ImportFrom):
                        prefix = resolve_name("." * node.level + (node.module or ""), package) + "."
                    elif isinstance(node, ast.Import):
                        prefix = ""
                    else:
                        continue
                    for alias in node.names:
                        name = prefix + alias.name
                        where = f"{path.relative_to(root)}:{node.lineno} imports {name}"
                        if layer == "services":
                            self.assertFalse((name + ".").startswith(
                                ("cli.commands.", "cli.output.", "cli.__main__.")), where)
                            if package.startswith("cli.services.shared") and name.startswith("cli.services."):
                                self.assertTrue(name.startswith("cli.services.shared.") or name in {
                                    "cli.services.OWNER", "cli.services.ServiceError", "cli.services.require",
                                }, where)
                        elif name.startswith("cli.services."):
                            self.assertNotIn("._", name, where)
                        elif name.startswith("cli.commands."):
                            self.assertEqual(name.split(".")[:3], package.split(".")[:3], where)


class OutputContractTest(unittest.TestCase):
    def test_success_is_one_json_object(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = output.success("status", {"mode": "fixed"})
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(payload["schemaVersion"], 1)
        self.assertEqual(payload["command"], "status")
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["mode"], "fixed")

    def test_fail_carries_evidence_and_exit_code(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            code = output.fail("deploy", stage="runtime", message="boom",
                               code="runtime", exit_code=1, evidence="course/.evidence/x")
        payload = json.loads(stream.getvalue())
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["message"], "boom")
        self.assertEqual(payload["error"]["evidence"], "course/.evidence/x")


if __name__ == "__main__":
    unittest.main()
