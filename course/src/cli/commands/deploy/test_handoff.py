"""Control ownership and fault injection, without a Kubernetes cluster."""
import unittest
from unittest.mock import MagicMock, patch

from . import DeploymentError, deploy
from .modes import set_reservation


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock()
        self.env.params.side_effect = lambda mode: {"reservationReplicas": int(mode != "autoscaler")}
        self.env.save.side_effect = lambda name, value: value
        self.events = []
        self.modes = {key: MagicMock() for key in ("fixed", "autoscaler", "hpa")}
        self.modes["fixed"].start.side_effect = lambda env: self.events.append("fixed")
        self.modes["autoscaler"].start.side_effect = lambda env: self.events.append("autoscaler")
        for name in ("moderegistry", "status.snapshot", "render", "preflight", "verify", "assert_only_owner",
                     "stop_controllers", "install_baseline", "set_reservation", "_record_identity", "setup_lab",
                     "images.prepare", "status.budget_snapshot", "live_mode"):
            stub = patch("cli.commands.deploy.deploy." + name)
            stub.start()
            self.addCleanup(stub.stop)
        deploy.moderegistry.return_value = self.modes
        deploy.status.snapshot.return_value = {"mode": "fixed"}
        deploy.stop_controllers.side_effect = lambda env: self.events.append("stop")
        deploy.set_reservation.side_effect = lambda env, mode: self.events.append("reserve-" + mode)
        deploy.install_baseline.side_effect = lambda env, items: self.events.append("baseline")

    def test_precheck_does_not_touch_owner_or_budget(self):
        self.modes["autoscaler"].check.side_effect = DeploymentError("image")
        with self.assertRaisesRegex(DeploymentError, "image"):
            deploy.switch(self.env, "autoscaler")
        self.assertEqual(self.events, [])
        self.env.state.assert_not_called()
        self.env.cluster.scale.assert_not_called()

    def test_both_directions(self):
        deploy.switch(self.env, "autoscaler")
        deploy.status.snapshot.return_value = {"mode": "autoscaler"}
        deploy.switch(self.env, "fixed")
        self.assertEqual(self.events, ["stop", "reserve-autoscaler", "baseline", "autoscaler",
                                       "stop", "reserve-fixed", "baseline", "fixed"])

    def test_unconfirmed_shutdown_blocks_all_starts(self):
        deploy.stop_controllers.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            deploy.switch(self.env, "fixed")
        self.assertEqual(self.events, [])
        self.assertEqual(self.env.state.call_args.args[0], "switch-failed")

    def test_failure_recovers_only_after_confirmed_shutdown(self):
        self.modes["autoscaler"].start.side_effect = DeploymentError("readiness failed")
        with self.assertRaisesRegex(DeploymentError, "readiness"):
            deploy.switch(self.env, "autoscaler")
        self.assertEqual(self.events, ["stop", "reserve-autoscaler", "baseline",
                                       "stop", "reserve-fixed", "baseline", "fixed"])
        self.assertEqual(self.env.state.call_args.kwargs["lastSwitchFailure"]["recoveredMode"], "fixed")

    def test_failed_cleanup_does_not_restore_reservation(self):
        self.modes["autoscaler"].start.side_effect = DeploymentError("start")
        deploy.stop_controllers.side_effect = [None, TimeoutError("still live")]
        with self.assertRaisesRegex(DeploymentError, "start"):
            deploy.switch(self.env, "autoscaler")
        self.assertEqual(self.events, ["reserve-autoscaler", "baseline"])
        self.assertIn("still live", self.env.state.call_args.kwargs["recoveryError"])

    def test_waits_for_zero_pods_and_released_quota(self):
        self.env.control_plane = {"controlQuotaName": "budget", "controlRequests": {"cpu": "200m", "memory": "256Mi"}}
        self.env.cluster.get.side_effect = [
            {"metadata": {"labels": deploy.OWNER}, "spec": {"replicas": 1}},
            {"status": {"used": {"requests.cpu": "200m", "requests.memory": "256Mi"}}},
            {"status": {"used": {"requests.cpu": "0", "requests.memory": "0"}}}]
        set_reservation(self.env, "autoscaler")
        self.assertEqual(self.env.cluster.wait_workload.call_args.kwargs["replicas"], 0)
        released = self.env.cluster.wait_for.call_args.args[1]
        self.assertFalse(released())
        self.assertTrue(released())

    def test_idempotence_and_rebuild(self):
        deploy.live_mode.return_value = "autoscaler"
        self.env.b2.identity = {"paramsSha256": "p", "controllerConfigSha256": "c", "controllerImageDigest": "i"}
        self.env.b2.objects = []
        desired, _ = deploy._identity(self.env, "autoscaler", [])
        for key in (None, "manifestSha256", "controllerImageDigest", "paramsSha256", "controllerConfigSha256"):
            self.env.state.return_value = {**desired, **({key: "old"} if key else {})}
            with self.subTest(key=key), patch.object(deploy, "switch") as switch:
                deploy._run(self.env, mode="autoscaler", smoke=False)
                self.assertEqual(switch.call_count, int(key is not None))


class ConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock()
        self.env.cluster.operation_timeout_seconds = 90
        self.settle = self.enterContext(patch.object(deploy.time, "sleep"))
        self.mode = self.enterContext(patch.object(deploy, "live_mode", return_value="autoscaler"))
        self.snapshot = self.enterContext(patch.object(deploy, "_verify_once"))

    def test_first_cycle_can_scale_while_deploy_is_verifying(self):
        self.snapshot.side_effect = [deploy.RolloutPending("carts 1/3"), {"passed": True}]
        self.assertTrue(deploy.verify(self.env)["passed"])
        self.settle.assert_called_once()
        self.env.check_lease.assert_called_once()

    def test_timeout_is_bounded_and_fixed_fails_immediately(self):
        self.snapshot.side_effect = deploy.RolloutPending("carts 1/3")
        for mode, timeout in (("autoscaler", 0), ("fixed", 90)):
            self.mode.return_value = mode
            self.env.cluster.operation_timeout_seconds = timeout
            with self.subTest(mode=mode), self.assertRaises(deploy.RolloutPending):
                deploy.verify(self.env)
        self.settle.assert_not_called()

    def test_no_retry_on_other_verification_errors(self):
        self.snapshot.side_effect = DeploymentError("Running image drift")
        with self.assertRaisesRegex(DeploymentError, "image drift"):
            deploy.verify(self.env)
        self.settle.assert_not_called()
