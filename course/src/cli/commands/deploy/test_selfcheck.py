"""验收检查注册表的离线测试；不访问集群。"""
import unittest
from unittest.mock import MagicMock, call, patch

from cli.commands.deploy import DeploymentError
from cli.commands.deploy import selfcheck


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


class AutoscalerAcceptanceTest(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock(targets=["catalog"])
        self.running = {
            "controller": {"healthy": True, "ready": 1, "pods": ["pod"], "configSha256": "cfg"},
            "recordedState": {"controllerConfigSha256": "cfg"}, "hpas": [],
        }
        restored = {"controller": {"pods": []}, "hpas": []}
        self.enterContext(patch.object(selfcheck, "live_mode", return_value="fixed"))
        self.enterContext(patch.object(selfcheck.deploy, "verify", return_value={"mode": "fixed"}))
        self.switch = self.enterContext(patch.object(selfcheck.deploy, "switch", side_effect=[self.running, restored]))
        self.scale = self.enterContext(patch.object(
            selfcheck.scale, "scale_service", side_effect=DeploymentError("scale requires fixed mode"),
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


if __name__ == "__main__":
    unittest.main()
