"""cli 命令面与输出契约的离线测试；不访问集群，不读写证据目录。"""

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lib.config import ConfigError

from cli import output
from cli.__main__ import main


class CliContractTest(unittest.TestCase):
    """验证 README 第 3 节的命令面、JSON 契约与退出码。"""

    def run_cli(self, *argv: str) -> tuple[int, str]:
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(io.StringIO()):
            code = main(argv)
        return code, stdout.getvalue()

    def test_unknown_command_exits_usage(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(["unknown"])
        self.assertEqual(caught.exception.code, 2)

    def test_query_uses_overlay_without_deployment_side_effects(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "kustomization.yaml").write_text("namespace: query-only\n", encoding="utf-8")
        with (mock.patch("cli.services.runtime.ProjectSettings") as projects,
              mock.patch("cli.services.runtime.Cluster") as clients,
              mock.patch("cli.commands.deploy.guard.OperationLock") as lock,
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
        """无集群环境（配置加载必然失败）时命令以退出码 1 报 runtime 错。

        mock 掉 ProjectSettings 保证离线确定性：不依赖真实 kubeconfig 状态。
        """
        cases = (
            ("deploy", "hpa"),
            ("status",),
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

    def test_events_bad_since_is_usage_error(self):
        """events --since 10d 稳定返回 exit 2 且不产生副作用（不构造 Session）。"""
        code, stdout = self.run_cli("events", "--since", "10d")
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")

    def test_observe_non_positive_duration_is_usage_error(self):
        """observe --duration -1 稳定返回 exit 2，且不创建记录目录。"""
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "records"
            code, stdout = self.run_cli("observe", "--records-dir", str(target),
                                        "--duration", "-1")
            self.assertFalse(target.exists())
        self.assertEqual(code, 2)
        payload = json.loads(stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "usage")

    def test_observe_requires_records_dir(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(["observe"])
        self.assertEqual(caught.exception.code, 2)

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

    def test_scale_requires_service_and_replicas(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                main(["scale"])
        self.assertEqual(caught.exception.code, 2)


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
