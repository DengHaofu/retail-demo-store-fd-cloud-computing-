"""离线验证命令如何选择验收项目、管理子进程和保存证据。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, call, patch

from cli.commands.deploy import DeploymentError
from cli.commands.deploy import selfcheck
from cli.services import ScaleRejected


class AcceptanceRegistryTest(unittest.TestCase):
    def test_default_checks_are_the_eight_platform_checks(self):
        self.assertEqual(selfcheck.DEFAULT_CHECKS, (
            "budget", "ownership", "shared", "persistence",
            "hpa-catalog", "hpa-carts", "restart", "restore",
        ))
        self.assertNotIn("restart-desktop", selfcheck.DEFAULT_CHECKS)
        self.assertIn("restart-desktop", selfcheck.OPTIONAL_CHECKS)

    def test_unknown_check_is_rejected_before_any_cluster_access(self):
        with self.assertRaisesRegex(DeploymentError, "Unknown acceptance check"):
            selfcheck.check(object(), ["bogus"])

    def test_optional_checks_require_individual_selection(self):
        for names in (["budget", "restart-desktop"], ["autoscaler", "shared"],
                      ["autoscaler", "restart-desktop"]):
            with self.subTest(names=names), self.assertRaisesRegex(DeploymentError, "separately"):
                selfcheck.check(object(), names)

    def test_status_without_check_flag_never_runs_acceptance(self):
        env = MagicMock()
        status = selfcheck.status
        with (
            patch.object(status, "command_run", side_effect=lambda name, fn: fn(env)),
            patch.object(status, "snapshot", return_value={"mode": "fixed"}),
            patch.object(status, "budget_snapshot", return_value={}),
            patch.object(selfcheck, "check") as run_checks,
        ):
            for names in (None, ["budget"], ["autoscaler"], ["restart-desktop"]):
                with self.subTest(names=names):
                    self.assertEqual(status.run(checks=names)["mode"], "fixed")
            run_checks.assert_not_called()
            env.mutation.assert_not_called()

    def test_budget_check_includes_report_and_pending_evidence(self):
        env = MagicMock()
        probe = {"quotaRejection": "exceeded quota", "pendingPodUid": "p", "pendingCpuRequestMilli": 701}

        def probe_budget(*args, on_pending, **kwargs):
            on_pending({"metadata": {"uid": "p"}})
            return probe

        with (patch.object(selfcheck.status, "budget_snapshot", return_value={"memoryMi": 30}),
              patch.object(selfcheck.acceptance, "probe_budget", side_effect=probe_budget)):
            result = selfcheck.check_budget(env)
        self.assertEqual(result, {"passed": True, "budget": {"memoryMi": 30}, **probe})
        env.save.assert_called_once_with("budget-pending", {"metadata": {"uid": "p"}})

    def test_competition_needs_structured_busy_evidence(self):
        env = MagicMock()
        payload = {"ok": False, "command": "deploy",
                   "error": {"code": "runtime", "message": "Lease", "evidence": "relative"}}
        with (patch.object(selfcheck.subprocess, "run") as launch,
              patch.object(selfcheck, "read_json", return_value={"reason": "other"}) as read):
            process = launch.return_value
            process.returncode = 1
            process.stdout = json.dumps(payload)
            self.assertFalse(selfcheck._competing_deploy(env))
            read.assert_called_once_with(selfcheck.REPO_ROOT / "relative" / "lease-busy.json")
            read.return_value = {"reason": "lease_busy"}
            payload["error"]["message"] = "占用"
            process.stdout = json.dumps(payload)
            self.assertTrue(selfcheck._competing_deploy(env))
            process.returncode = 2
            self.assertFalse(selfcheck._competing_deploy(env))


class HpaCleanupTest(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock(evidence=Path(self.enterContext(tempfile.TemporaryDirectory())), namespace="shop")
        self.env.cluster.base_args.return_value = ["kubectl"]
        self.env.settings.params.return_value = {"replicas": {"catalog": 1}, "minReplicas": 1}
        self.enterContext(patch.object(selfcheck, "metrics_available", return_value=True))
        self.enterContext(patch.object(selfcheck.probes, "seed", return_value={"customer": "test"}))
        self.enterContext(patch("time.sleep"))
        self.switch = self.enterContext(patch.object(selfcheck.deploy, "switch"))
        self.popen = self.enterContext(patch.object(selfcheck.subprocess, "Popen"))

        def launch(*args, stdout, **kwargs):
            if self.popen.call_count == 2 and self.fail_start:
                raise OSError("launch failed")
            stdout.write('{"completed": 3}\n')
            process = MagicMock(returncode=0)
            process.poll.return_value = 0
            return process

        self.fail_start = False
        self.popen.side_effect = launch

    def test_hpa_start_failure_still_restores_fixed(self):
        self.fail_start = True
        with self.assertRaisesRegex(OSError, "launch failed"):
            selfcheck.check_hpa(self.env, "catalog")
        self.assertEqual(self.switch.call_args_list, [call(self.env, "hpa"), call(self.env, "fixed")])
        self.assertTrue(self.popen.call_args.kwargs["stdout"].closed)

    def test_restore_failure_does_not_mask_hpa_failure(self):
        self.switch.side_effect = [{}, DeploymentError("restore failed")]
        with self.assertRaisesRegex(DeploymentError, "expansion") as failed:
            selfcheck.check_hpa(self.env, "catalog")
        self.assertIn("restore failed", str(failed.exception.__notes__))

    def test_sampling_error_reaps_the_local_process(self):
        process = MagicMock()
        process.poll.return_value = None
        process.wait.side_effect = [selfcheck.subprocess.TimeoutExpired("load", 5), 0]
        self.popen.side_effect = None
        self.popen.return_value = process
        with self.assertRaisesRegex(DeploymentError, "lost"):
            selfcheck._run_load(self.env, "load", ["kubectl"], MagicMock(side_effect=DeploymentError("lost")))
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_args_list, [call(timeout=5), call()])


class AutoscalerAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock(targets=["catalog"])
        self.env.settings.targets = self.env.targets
        self.running = {
            "controller": {"healthy": True, "ready": 1, "pods": ["pod"], "configSha256": "cfg"},
            "recordedState": {"controllerConfigSha256": "cfg"}, "hpas": [],
        }
        restored = {"controller": {"pods": []}, "hpas": []}
        self.enterContext(patch.object(selfcheck, "live_mode", return_value="fixed"))
        self.enterContext(patch.object(selfcheck.deploy, "verify", return_value={"mode": "fixed"}))
        self.switch = self.enterContext(patch.object(selfcheck.deploy, "switch", side_effect=[self.running, restored]))
        self.scale = self.enterContext(patch.object(
            selfcheck.scale, "scale_service", side_effect=ScaleRejected("拒绝伸缩"),
        ))

    def test_autoscaler_check_rejects_manual_scale_then_restores_fixed_without_data_reset(self):
        with patch.object(selfcheck.restore_module, "restore_data") as reset:
            result = selfcheck.check(self.env, ["autoscaler"])
        self.assertEqual(self.switch.call_args_list, [call(self.env, "autoscaler"), call(self.env, "fixed")])
        self.scale.assert_called_once_with(self.env, "catalog", 1)
        self.assertTrue(result["checks"]["autoscaler"]["scaleRejected"])
        self.assertTrue(result["checks"]["autoscaler"]["reservationRestored"])
        self.assertEqual(result["finalState"]["mode"], "fixed")
        reset.assert_not_called()

    def test_lost_lease_prevents_switch_in_finally(self):
        def lose_lease(*args, **kwargs):
            self.env.check_lease.side_effect = DeploymentError("lease lost")
            raise DeploymentError("lease lost")

        self.env.cluster.wait_workload.side_effect = lose_lease
        with self.assertRaisesRegex(DeploymentError, "lease lost"):
            selfcheck.check(self.env, ["autoscaler"])
        self.switch.assert_called_once_with(self.env, "autoscaler")
        self.scale.assert_not_called()

    def test_unrelated_failure_is_not_a_scale_rejection(self):
        self.scale.side_effect = DeploymentError("scale requires fixed mode")
        with self.assertRaises(DeploymentError):
            selfcheck.check(self.env, ["autoscaler"])
        self.assertEqual(self.switch.call_args_list, [call(self.env, "autoscaler"), call(self.env, "fixed")])


if __name__ == "__main__":
    unittest.main()
