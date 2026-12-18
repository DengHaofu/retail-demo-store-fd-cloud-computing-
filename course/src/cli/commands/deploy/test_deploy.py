"""Exercise the lab setup call path without a cluster."""
import unittest
from unittest.mock import MagicMock, patch

from cli.services.shared.settings import ProjectSettings
from lib.config import sha256_file

from . import DeploymentError, command_run, deploy


class ImageStoreTests(unittest.TestCase):
    def test_checkout_matches_pinned_manifest_bytes(self):
        settings = ProjectSettings()
        metrics = settings.metrics_config
        for path, config in ((settings.base_manifest, settings.upstream),
                             (settings.resolve(metrics['manifest']), metrics)):
            with self.subTest(file=path.name):
                self.assertEqual(sha256_file(path), config['manifestSha256'])
        self.assertNotIn(b'\r', settings.image_lock_path.read_bytes())

    def test_classic_store_rejected_before_mutation(self):
        with patch('cli.commands.deploy.context.DeployContext') as factory:
            env = factory.return_value
            env.docker_run.return_value = '[["Backing Filesystem","extfs"]]'
            operation = MagicMock()
            for command in ('deploy', 'scale', 'restore'):
                with self.subTest(command=command), self.assertRaisesRegex(DeploymentError, 'containerd'):
                    command_run(command, operation)
            operation.assert_not_called()
            env.docker_run.return_value = '[["driver-type","io.containerd.snapshotter.v1"]]'
            command_run('deploy', operation)
            operation.assert_called_once_with(env)

    def test_diagnostics_and_stop_do_not_require_containerd(self):
        with patch('cli.commands.deploy.context.DeployContext') as factory:
            for command in ('status', 'status-check', 'stop'):
                self.assertTrue(command_run(command, lambda env: True))
            factory.return_value.docker_run.assert_not_called()


class DeploymentCommandTests(unittest.TestCase):
    def test_over_budget_deployment_fails_before_shopping(self):
        env = MagicMock()
        report = {"passed": False, "reason": "Shared cpu budget cannot fit"}
        with (patch.object(deploy, "_apply", return_value=(MagicMock(), {})),
              patch.object(deploy.status, "budget_snapshot", return_value=report),
              patch.object(deploy.probes, "smoke") as smoke,
              self.assertRaisesRegex(DeploymentError, report["reason"])):
            deploy._run(env, mode="fixed", smoke=True)
        smoke.assert_not_called()

    def test_status_uses_recorded_identity_even_after_checkout_change(self):
        identity = dict(mode='hpa', version='v1', digest='store', paramsSha256='p', manifestSha256='m')
        with patch('cli.commands.deploy.context.DeployContext') as factory:
            result = command_run('status', lambda env: {'mode': 'hpa', 'recordedState': identity})
            factory.return_value.state.assert_not_called()
            for key, value in identity.items():
                self.assertEqual(result[key], value)

    def test_rejects_b2_smoke_before_mutation(self):
        env = MagicMock()
        with self.assertRaisesRegex(DeploymentError, "smoke"):
            deploy._run(env, mode="autoscaler", smoke=True)
        env.mutation.assert_not_called()
