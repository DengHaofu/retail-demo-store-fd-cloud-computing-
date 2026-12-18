"""隔离配置、子进程协议和租约的离线用例。"""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, call, patch

from cli.services import ServiceError
from cli.services.shared import guard
from cli.services.shared.settings import ProjectSettings
from lib.storage import read_json, write_json_atomic

from . import platform


class IsolationTests(unittest.TestCase):
    def test_rejects_unconfirmed_or_shared_targets_before_creating_session(self):
        with patch.object(platform, "Session") as session:
            for confirmed, overlay, state in (("retail-dev", "retail-dev", "dev-record"),
                                             ("dev-one", "dev-two", "dev-record"),
                                             ("dev-one", "dev-one", "environment-state")):
                settings = Mock(control_plane={"stateConfigMap": state})
                with (self.subTest(confirmed=confirmed, overlay=overlay, state=state),
                      patch.object(platform.manifests, "overlay_namespace", return_value=overlay),
                      self.assertRaises(ServiceError), platform.open_platform(settings, confirmed, Path("."))):
                    self.fail("Unsafe target")
            session.assert_not_called()

    def test_snapshot_preserves_cluster_access_without_copying_credentials(self):
        settings = ProjectSettings()
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        root = tmp / "course"
        copied = ProjectSettings(platform._snapshot(settings, root))
        copied.validate_deployment()
        self.assertEqual(copied.kubeconfig_path, settings.kubeconfig_path)
        self.assertEqual(copied.resolve(copied.local["evidenceDir"]), tmp / "commands")
        self.assertTrue(copied.control_plane_path.is_relative_to(root))
        self.assertTrue(copied.image_lock_path.is_relative_to(root))
        self.assertEqual(copied.control_plane, settings.control_plane)
        self.assertTrue((root / "src/cli/__main__.py").is_file())
        self.assertFalse(list(root.rglob("kubeconfig")))
        self.assertFalse(list(root.rglob("private")))


class PlatformTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.index = platform._snapshot(ProjectSettings(), root / "course")

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.proof = self.root / "commands/subprocess"
        self.proof.mkdir(parents=True)
        self.settings = ProjectSettings(self.index)
        self.session = Mock(settings=self.settings)
        catalog = Mock(namespace="dev-test", container_images=[])
        self.enterContext(patch.object(platform.manifests, "load_catalog", return_value=catalog))
        self.env = platform.Platform(self.session, "dev-test", self.root, self.settings.cluster_config_path)
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.lease = self.enterContext(patch.object(guard, "OperationLock")).return_value
        self.state = self.enterContext(patch.object(guard, "read_state", return_value={"phase": "ready", "mode": "fixed"}))
        self.live_mode = self.enterContext(patch.object(platform.rollout, "live_mode", return_value="fixed"))
        self.refusal = {
            "schemaVersion": 1, "command": "deploy", "ok": False,
            "error": {"code": "runtime", "evidence": "commands/subprocess", "message": "operation failed"},
        }

    def reply(self, payload: dict, code: int = 0):
        self.run.return_value = Mock(returncode=code, stdout=json.dumps(payload), stderr="diagnostic")

    def test_rendered_namespace_must_match_before_cli(self):
        with self.assertRaisesRegex(ServiceError, "Rendered"):
            platform.Platform(self.session, "dev-other", self.root, self.settings.cluster_config_path)
        self.run.assert_not_called()

    def test_cli_uses_isolated_src_and_keeps_command_record(self):
        payload = {"schemaVersion": 1, "command": "query services", "ok": True}
        self.reply(payload)
        self.assertEqual(self.env.cli("query", "services"), payload)
        args, kwargs = self.run.call_args
        self.assertEqual(args[0][1:], ["-B", "-m", "cli", "query", "services"])
        self.assertEqual(kwargs["cwd"], self.index.parents[1] / "src")
        self.assertEqual(kwargs["env"]["PYTHONPATH"], str(kwargs["cwd"]))
        record = read_json(next(self.root.glob("*-cli.json")))
        self.assertEqual(record["exitCode"], 0)
        self.assertEqual(record["stderr"], "diagnostic")
        self.assertEqual(json.loads(record["stdout"]), payload)

    def test_cli_and_fixture_have_disjoint_leases(self):
        self.reply({"schemaVersion": 1, "command": "deploy", "ok": True})
        with self.env.mutation():
            self.env.check_lease()
            with self.assertRaisesRegex(ServiceError, "Release"):
                self.env.cli("deploy", "fixed")
            self.run.assert_not_called()
        self.lease.release.assert_called_once()
        self.env.cli("deploy", "fixed")
        self.run.assert_called_once()

    def test_lost_fixture_lease_stops_all_future_writes(self):
        with self.assertRaises(guard.LeaseLost), self.env.mutation():
            self.lease.check.side_effect = guard.LeaseLost("lost")
            self.env.check_lease()
        self.lease.release.assert_called_once()
        with self.assertRaisesRegex(ServiceError, "authority"):
            self.env.cli("deploy", "fixed")
        self.run.assert_not_called()

    def test_mode_change_during_handoff_prevents_fixture_and_followup_writes(self):
        self.live_mode.return_value = "autoscaler"
        with self.assertRaisesRegex(ServiceError, "Control mode"), self.env.mutation():
            self.fail("Cannot enter a fixture after unexpected takeover")
        self.lease.release.assert_called_once()
        with self.assertRaisesRegex(ServiceError, "authority"):
            self.env.cli("deploy", "fixed")
        self.run.assert_not_called()

    def test_busy_or_lost_child_lease_prevents_cleanup_writes(self):
        for marker, reason in (("lease-busy", "lease_busy"), ("rejection", "lease_lost")):
            with self.subTest(marker=marker):
                self.env._blocked = False
                path = write_json_atomic(self.proof / f"{marker}.json", {"reason": reason})
                self.reply(self.refusal, 1)
                with self.assertRaises(ServiceError):
                    self.env.cli("deploy", "fixed")
                with self.assertRaisesRegex(ServiceError, "authority"):
                    self.env.cli("restore")
                path.unlink()

    def test_unverified_child_outcome_prevents_followup_writes(self):
        self.run.side_effect = subprocess.TimeoutExpired("cli", 30)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.env.cli("deploy", "hpa")
        with self.assertRaisesRegex(ServiceError, "authority"):
            self.env.cli("deploy", "fixed")
        self.run.assert_called_once()

    def test_competition_requires_structured_busy_evidence_and_code_one(self):
        self.state.return_value["mode"] = "hpa"
        self.live_mode.return_value = "hpa"
        for code, reason in ((1, "other"), (2, "lease_busy"), (1, "lease_busy")):
            with self.subTest(code=code, reason=reason):
                self.env._blocked = False
                self.reply(self.refusal, code)
                write_json_atomic(self.proof / "lease-busy.json", {"reason": reason})
                if (code, reason) == (1, "lease_busy"):
                    self.assertEqual(self.env.compete(), self.refusal)
                else:
                    with self.assertRaises(ServiceError):
                        self.env.compete()
        self.assertEqual(self.lease.acquire.call_count, 3)
        self.assertEqual(self.lease.release.call_count, 3)

    def test_scale_refusal_requires_matching_command_and_reason(self):
        self.refusal["command"] = "scale"
        self.reply(self.refusal, 1)
        write_json_atomic(self.proof / "rejection.json", {"reason": "scale_rejected"})
        self.assertEqual(self.env.reject_scale("catalog", 1), self.refusal)
        self.refusal["command"] = "deploy"
        self.reply(self.refusal, 1)
        with self.assertRaisesRegex(ServiceError, "Invalid CLI"):
            self.env.reject_scale("catalog", 1)

    def test_unrelated_application_failure_is_not_a_refusal_but_allows_cleanup(self):
        self.refusal["command"] = "scale"
        self.reply(self.refusal, 1)
        with self.assertRaisesRegex(ServiceError, "failed"):
            self.env.reject_scale("catalog", 1)
        self.reply({"schemaVersion": 1, "command": "deploy", "ok": True})
        self.env.cli("deploy", "fixed")

    def test_missing_controller_changes_only_the_snapshot_and_restores_on_failure(self):
        path = self.settings.control_plane_path
        original = read_json(path)

        def verify(*args, **kwargs):
            self.assertEqual(read_json(path)["controller"], {})
            self.assertEqual(ProjectSettings().control_plane, original)
            raise RuntimeError("injected failure")

        self.run.side_effect = verify
        with self.assertRaisesRegex(RuntimeError, "injected"):
            self.env.reject_missing()
        self.assertEqual(read_json(path), original)

    def test_evidence_must_stay_inside_run(self):
        self.refusal["error"]["evidence"] = "commands/../../other"
        self.reply(self.refusal, 1)
        with self.assertRaisesRegex(ServiceError, "evidence path"):
            self.env.reject_missing()

    def test_check_is_read_only_and_does_not_restore_write_authority(self):
        self.env._blocked = True
        payload = {"command": "check", "schemaVersion": 1, "ok": True, "passed": True}
        self.reply(payload)
        self.assertEqual(self.env.cli("check"), payload)
        self.assertEqual(self.run.call_args.args[0][1:], ["-B", "-m", "cli", "check"])
        self.lease.acquire.assert_not_called()
        with self.assertRaisesRegex(ServiceError, "authority"):
            self.env.cli("deploy", "fixed")
        self.run.assert_called_once()

    def test_check_rejects_status_response(self):
        self.reply({"command": "status", "schemaVersion": 1, "ok": True})
        with self.assertRaisesRegex(ServiceError, "Invalid CLI response for check"):
            self.env.cli("check")

    def test_health_check_alone_does_not_prove_deployment_identity(self):
        payload = {"command": "check", "schemaVersion": 1, "ok": True, "passed": True,
                   "checks": {"storage": {"passed": True}}, "mode": "fixed",
                   "recordedState": {"mode": "fixed", "phase": "ready", "manifestSha256": "wrong"}}
        self.reply(payload)
        with (patch.object(platform.images, "check_image_store"),
              patch.object(platform.manifests, "render_manifest", return_value=Mock(identity={"manifestSha256": "ok"})),
              self.assertRaisesRegex(ServiceError, "recorded deployment")):
            self.env.verify_fixed()
        self.lease.acquire.assert_not_called()

    def test_unstable_or_nonfixed_modes_fail_before_verification(self):
        with (patch.object(platform.images, "check_image_store"),
              patch.object(platform.rollout, "verify_deployment") as verify):
            for mode, phase in (("fixed", "stopped"), ("fixed", "switching"), ("autoscaler", "ready")):
                payload = {"command": "check", "schemaVersion": 1, "ok": True, "passed": True,
                           "checks": {"storage": {"passed": True}}, "mode": mode,
                           "recordedState": {"mode": mode, "phase": phase}}
                self.reply(payload)
                with self.subTest(mode=mode, phase=phase), self.assertRaisesRegex(ServiceError, "fixed"):
                    self.env.verify_fixed()
        verify.assert_not_called()
        self.lease.acquire.assert_not_called()

    def test_sampling_error_reaps_the_local_process(self):
        process = MagicMock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("load", 5), 0]
        with (patch.object(subprocess, "Popen", return_value=process) as launch,
              self.assertRaisesRegex(ServiceError, "lost")):
            self.env.run_load("load", ["kubectl"], Mock(side_effect=ServiceError("lost")))
        self.assertTrue(launch.call_args.kwargs["stdout"].closed)
        process.terminate.assert_called_once()
        process.kill.assert_called_once()
        self.assertEqual(process.wait.call_args_list, [call(timeout=5), call()])
