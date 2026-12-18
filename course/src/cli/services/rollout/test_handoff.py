"""模拟计划过期、租约丢失和切换失败，验证控制权交接和恢复流程。"""
import unittest
from unittest.mock import MagicMock, patch

from cli.services import OWNER, ServiceError
from cli.services.manifests import DeploymentSpec
from . import baseline, execution
from .modes import Control, set_reservation
from .planning import Action, Current, plan_deployment


def spec_for(mode):
    fixed = dict(mode="fixed", version="v1", digest="app", paramsSha256="f", manifestSha256="baseline")
    identity = {**fixed, "mode": mode, "paramsSha256": "params", "manifestSha256": "manifest"}
    if mode == "autoscaler":
        identity.update(controllerImageDigest="image", controllerConfigSha256="config")
    return DeploymentSpec([], [], identity, fixed, [])


class PlanningTests(unittest.TestCase):
    def test_first_install_and_fixed_baseline(self):
        for mode in ("fixed", "hpa", "autoscaler"):
            self.assertEqual(plan_deployment(spec_for(mode), Current("missing", {})).action, Action.INSTALL)
        spec = spec_for("fixed")
        self.assertEqual(plan_deployment(spec, Current("fixed", spec.identity)).action, Action.RECONCILE)
        self.assertEqual(plan_deployment(spec, Current("hpa", {})).action, Action.SWITCH)

    def test_reject_conflicting_ownership_or_incomplete_restore(self):
        for state in (Current("CONFLICT", {}), Current("fixed", {"phase": "restoring"}),
                      Current("fixed", {"phase": "restore-failed"})):
            with self.assertRaises(ServiceError):
                plan_deployment(spec_for("hpa"), state)

    def test_only_matching_hpa_and_controller_can_be_reused(self):
        for mode in ("hpa", "autoscaler"):
            spec = spec_for(mode)
            for key in (None, *spec.identity):
                recorded = dict(spec.identity)
                if key is not None:
                    recorded[key] = "old"
                with self.subTest(mode=mode, key=key):
                    plan = plan_deployment(spec, Current(mode, recorded))
                    self.assertEqual(plan.action, Action.REUSE if key is None else Action.RECONCILE)


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.events = []
        self.cluster = MagicMock()
        self.check = MagicMock()
        self.config = {"controlNamespace": "control", "reservationDeployment": "reserve"}
        control = Control(self.cluster, "store", self.config, [], MagicMock(), self.check, MagicMock(), MagicMock())
        self.ops = execution.Rollout(control, MagicMock(), MagicMock(), MagicMock(), MagicMock(),
                                   MagicMock(), MagicMock(), MagicMock())
        self.modes = {key: MagicMock() for key in ("fixed", "autoscaler", "hpa")}
        for mode, driver in self.modes.items():
            driver.start.side_effect = lambda control, key=mode: self.events.append(key)
        for name in ("moderegistry", "stop_controllers", "set_reservation",
                     "preflight", "install_baseline", "setup_lab", "verify_deployment", "read_current"):
            self.enterContext(patch.object(execution, name))
        execution.moderegistry.return_value = self.modes
        execution.stop_controllers.side_effect = lambda control: self.events.append("stop")
        execution.set_reservation.side_effect = lambda control, mode: self.events.append("reserve-" + mode)
        execution.install_baseline.side_effect = lambda *args: self.events.append("baseline")

    def switch(self, mode, current="fixed"):
        actual = Current(current, {})
        execution.read_current.return_value = actual
        execution.verify_deployment.return_value = {"mode": mode}
        return execution.apply_deployment(plan_deployment(spec_for(mode), actual), ops=self.ops)

    def test_first_install_keeps_preflight_and_handoff_but_installs_once(self):
        for mode in ("hpa", "autoscaler"):
            with self.subTest(mode=mode):
                self.events.clear()
                execution.install_baseline.reset_mock()
                execution.preflight.reset_mock()
                self.cluster.apply.reset_mock()
                self.switch(mode, current="missing")
                self.assertEqual(self.events, ["reserve-fixed", "baseline", "fixed",
                                               "stop", "reserve-" + mode, mode])
                execution.install_baseline.assert_called_once()
                self.assertEqual([c.kwargs.get("switching", False) for c in execution.preflight.call_args_list],
                                 [False, True])
                self.assertTrue(self.modes[mode].check.called)
                self.assertTrue(self.cluster.apply.called)
                self.assertTrue(all(c.kwargs["dry_run"] for c in self.cluster.apply.call_args_list))

    def test_first_install_failure_reinstalls_and_verifies_fixed(self):
        self.modes["hpa"].start.side_effect = ServiceError("HPA failed")
        with self.assertRaisesRegex(ServiceError, "HPA failed"):
            self.switch("hpa", current="missing")
        self.assertEqual(self.events, ["reserve-fixed", "baseline", "fixed", "stop", "reserve-hpa",
                                       "stop", "reserve-fixed", "baseline", "fixed"])
        self.assertEqual(execution.verify_deployment.call_args.kwargs["target"], "fixed")
        self.assertEqual(self.ops.record_phase.call_args.kwargs["lastSwitchFailure"]["recoveredMode"], "fixed")

    def test_stale_plan_and_lost_lease_block_first_write(self):
        plan = plan_deployment(spec_for("hpa"), Current("fixed", {}))
        execution.read_current.return_value = Current("autoscaler", {})
        with self.assertRaisesRegex(ServiceError, "changed"):
            execution.apply_deployment(plan, ops=self.ops)
        self.check.side_effect = ServiceError("lease lost")
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.switch("hpa")
        self.assertEqual(self.events, [])
        execution.setup_lab.assert_not_called()

    def test_switch_writes_target_hashes_before_first_snapshot(self):
        recorded = {"mode": "fixed"}
        self.ops.record_phase.side_effect = lambda phase, **details: recorded.update(details)
        self.ops.snapshot.side_effect = lambda: {"recordedState": dict(recorded)}
        result = self.switch("hpa")
        for key, value in spec_for("hpa").identity.items():
            self.assertEqual(result.after["recordedState"][key], value)

    def test_reuse_verifies_without_handoff_or_replacement(self):
        for mode in ("hpa", "autoscaler"):
            spec = spec_for(mode)
            actual = Current(mode, spec.identity)
            execution.read_current.return_value = actual
            execution.verify_deployment.return_value = {"mode": mode}
            execution.apply_deployment(plan_deployment(spec, actual), ops=self.ops)
            self.modes[mode].check.assert_called_once()
        self.assertEqual(self.events, [])
        self.assertEqual([c.kwargs["target"] for c in execution.verify_deployment.call_args_list],
                         ["hpa", "autoscaler"])

    def test_lost_lease_during_handoff_keeps_original_failure(self):
        def fail(control):
            self.check.side_effect = ServiceError("lost lease")
            raise ServiceError("start failed")

        self.modes["autoscaler"].start.side_effect = fail
        with self.assertRaisesRegex(ServiceError, "start failed"):
            self.switch("autoscaler")
        self.assertEqual(self.events, ["stop", "reserve-autoscaler", "baseline"])
        self.ops.record_phase.assert_called_once_with("switching", requestedMode="autoscaler", error=None)
        self.assertIn("lost lease", self.ops.control.save.call_args.args[1]["stateError"])

    def test_precheck_does_not_touch_owner_or_budget(self):
        self.modes["autoscaler"].check.side_effect = ServiceError("image")
        with self.assertRaisesRegex(ServiceError, "image"):
            self.switch("autoscaler")
        self.assertEqual(self.events, [])
        self.ops.record_phase.assert_not_called()
        self.cluster.scale.assert_not_called()

    def test_both_directions(self):
        self.switch("autoscaler")
        self.switch("fixed", "autoscaler")
        self.assertEqual(self.events, ["stop", "reserve-autoscaler", "baseline", "autoscaler",
                                       "stop", "reserve-fixed", "baseline", "fixed"])

    def test_unconfirmed_shutdown_blocks_all_starts(self):
        execution.stop_controllers.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.switch("fixed", "autoscaler")
        self.assertEqual(self.events, [])
        self.assertEqual(self.ops.record_phase.call_args.args[0], "switch-failed")

    def test_failure_recovers_only_after_confirmed_shutdown(self):
        self.modes["autoscaler"].start.side_effect = ServiceError("readiness failed")
        with self.assertRaisesRegex(ServiceError, "readiness"):
            self.switch("autoscaler")
        self.assertEqual(self.events, ["stop", "reserve-autoscaler", "baseline",
                                       "stop", "reserve-fixed", "baseline", "fixed"])
        self.assertEqual(self.ops.record_phase.call_args.kwargs["lastSwitchFailure"]["recoveredMode"], "fixed")

    def test_recovery_must_verify_fixed_before_recording_success(self):
        self.modes["autoscaler"].start.side_effect = ServiceError("start failed")
        execution.verify_deployment.side_effect = ServiceError("fixed image drift")
        with self.assertRaisesRegex(ServiceError, "start failed"):
            self.switch("autoscaler")
        self.assertEqual(execution.verify_deployment.call_args.kwargs["target"], "fixed")
        self.assertEqual(self.ops.record_phase.call_args.args[0], "switch-failed")
        self.assertIn("fixed image drift", self.ops.record_phase.call_args.kwargs["recoveryError"])

    def test_failed_cleanup_does_not_restore_reservation(self):
        self.modes["autoscaler"].start.side_effect = ServiceError("start")
        execution.stop_controllers.side_effect = [None, TimeoutError("still live")]
        with self.assertRaisesRegex(ServiceError, "start"):
            self.switch("autoscaler")
        self.assertEqual(self.events, ["reserve-autoscaler", "baseline"])
        self.assertIn("still live", self.ops.record_phase.call_args.kwargs["recoveryError"])

    def test_waits_for_zero_pods_and_released_quota(self):
        self.ops.control.params.return_value = {"reservationReplicas": 0}
        self.config.update(controlQuotaName="budget", controlRequests={"cpu": "200m", "memory": "256Mi"})
        self.cluster.get.side_effect = [
            {"metadata": {"labels": OWNER}, "spec": {"replicas": 1}},
            {"status": {"used": {"requests.cpu": "200m", "requests.memory": "256Mi"}}},
            {"status": {"used": {"requests.cpu": "0", "requests.memory": "0"}}}]
        set_reservation(self.ops.control, "autoscaler")
        self.assertEqual(self.cluster.wait_workload.call_args.kwargs["replicas"], 0)
        released = self.cluster.wait_for.call_args.args[1]
        self.assertFalse(released())
        self.assertTrue(released())


class ConvergenceTests(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock()
        self.env.control.cluster.operation_timeout_seconds = 90
        self.settle = self.enterContext(patch.object(baseline.time, "sleep"))
        self.mode = self.enterContext(patch.object(baseline, "live_mode", return_value="autoscaler"))
        self.snapshot = self.enterContext(patch.object(baseline, "_verify_once"))

    def test_first_cycle_can_scale_while_deploy_is_verifying(self):
        self.snapshot.side_effect = [baseline.RolloutPending("carts 1/3"), {"passed": True}]
        self.assertTrue(baseline.verify_baseline(self.env)["passed"])
        self.settle.assert_called_once()
        self.env.control.check_lease.assert_called_once()

    def test_timeout_is_bounded_and_fixed_fails_immediately(self):
        self.snapshot.side_effect = baseline.RolloutPending("carts 1/3")
        for mode, timeout in (("autoscaler", 0), ("fixed", 90)):
            self.mode.return_value = mode
            self.env.control.cluster.operation_timeout_seconds = timeout
            with self.subTest(mode=mode), self.assertRaises(baseline.RolloutPending):
                baseline.verify_baseline(self.env)
        self.settle.assert_not_called()

    def test_no_retry_on_other_verification_errors(self):
        self.snapshot.side_effect = ServiceError("Running image drift")
        with self.assertRaisesRegex(ServiceError, "image drift"):
            baseline.verify_baseline(self.env)
        self.settle.assert_not_called()
