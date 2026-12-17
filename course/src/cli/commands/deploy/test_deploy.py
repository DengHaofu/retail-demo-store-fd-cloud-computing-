"""Exercise the lab setup call path without a cluster."""
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from cli.services.settings import ProjectSettings
from lib.config import sha256_file

from . import DeploymentError, command_run, deploy, manifest_sha256
from .deploy import setup_lab
from .images import prepare_metrics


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
        with patch('cli.commands.deploy.DeployContext') as factory:
            env = factory.return_value
            env.docker_run.return_value = '[["Backing Filesystem","extfs"]]'
            operation = MagicMock()
            for command in ('deploy', 'status-check', 'scale', 'restore'):
                with self.subTest(command=command), self.assertRaisesRegex(DeploymentError, 'containerd'):
                    command_run(command, operation)
            operation.assert_not_called()
            env.docker_run.return_value = '[["driver-type","io.containerd.snapshotter.v1"]]'
            command_run('deploy', operation)
            operation.assert_called_once_with(env)

    def test_diagnostics_and_stop_do_not_require_containerd(self):
        with patch('cli.commands.deploy.DeployContext') as factory:
            for command in ('status', 'stop'):
                self.assertTrue(command_run(command, lambda env: True))
            factory.return_value.docker_run.assert_not_called()


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.env = MagicMock()
        self.env.params.return_value = {'reservationReplicas': 1}
        self.env.version_info.return_value = {'version': 'v1', 'digest': 'sha256:app'}
        self.env.params_sha256.side_effect = lambda mode: mode + '-params'
        self.env.save.side_effect = lambda name, value: value
        self.base = [{'kind': 'Deployment', 'metadata': {'name': 'catalog'}}]
        self.hpa = [{'kind': 'HorizontalPodAutoscaler', 'metadata': {'name': 'catalog'}}]
        self.desired = dict(mode='hpa', version='v1', digest='sha256:app', paramsSha256='hpa-params',
                            manifestSha256=manifest_sha256(self.base + self.hpa))
        for name in ('moderegistry', 'assert_only_owner', 'stop_controllers', 'set_reservation', 'preflight',
                     'install_baseline', 'setup_lab', 'verify', 'images.prepare', 'status.budget_snapshot'):
            mock = patch('cli.commands.deploy.deploy.' + name)
            mock.start()
            self.addCleanup(mock.stop)

    def test_switch_writes_target_hashes_before_first_snapshot(self):
        recorded = dict(mode='fixed', paramsSha256='fixed-params', manifestSha256='old')
        self.env.state.side_effect = lambda phase, **details: recorded.update(details)
        with patch.object(deploy, 'render', return_value=self.base), \
             patch.object(deploy, '_mode_objects', return_value=self.hpa), \
             patch.object(deploy.status, 'snapshot', side_effect=lambda env: dict(recorded)):
            after = deploy.switch(self.env, 'hpa')
        for key, value in self.desired.items():
            self.assertEqual(after[key], value)

    def test_only_an_unchanged_hpa_can_skip_reapplication(self):
        for key in (None, 'paramsSha256', 'manifestSha256', 'digest', 'mode'):
            self.env.state.return_value = {**self.desired, **({key: 'old'} if key else {})}
            with self.subTest(key=key), patch.object(deploy, 'render', return_value=self.base), \
                 patch.object(deploy, '_mode_objects', return_value=self.hpa), \
                 patch.object(deploy, 'live_mode', return_value='hpa'), patch.object(deploy, 'switch') as switch:
                deploy._run(self.env, mode='hpa', smoke=False)
                self.assertEqual(switch.call_count, int(key is not None))

    def test_status_uses_recorded_identity_even_after_checkout_change(self):
        with patch('cli.commands.deploy.DeployContext') as factory:
            result = command_run('status', lambda env: {'mode': 'hpa', 'recordedState': self.desired})
            factory.return_value.version_info.assert_not_called()
            self.assertEqual(result['digest'], self.desired['digest'])
            self.assertEqual(result['manifestSha256'], self.desired['manifestSha256'])


class SetupLabTests(unittest.TestCase):
    @patch('cli.commands.deploy.images.sha256_file', return_value='locked')
    def test_metrics_rejects_another_digest_in_same_repository(self, _hash):
        env = MagicMock()
        env.metrics_config = {'manifest': 'metrics.yaml', 'manifestSha256': 'locked',
                              'image': 'registry/metrics@sha256:locked', 'version': '1'}
        env.docker_run.return_value = json.dumps([{
            'Os': 'linux', 'Architecture': 'amd64', 'RepoDigests': ['registry/metrics@sha256:other']}])
        with self.assertRaisesRegex(DeploymentError, 'digest missing or changed'):
            prepare_metrics(env)
        env.kind_load.assert_not_called()
        self.assertFalse(any(call.args[0] == 'tag' for call in env.docker_run.call_args_list))

    def test_metrics_manifest_is_rendered_and_patched_before_apply(self):
        env = MagicMock()
        env.metrics_config = {
            'manifest': 'metrics.yaml', 'manifestSha256': 'locked',
            'image': 'registry/metrics@sha256:123456789abcdef', 'version': '1', 'requests': {'cpu': '100m'},
            'resolutionSeconds': 15, 'insecureKubeletTls': True}
        env.resolve.return_value = Path('metrics.yaml')
        env.save.side_effect = lambda name, value: value
        env.docker_run.return_value = json.dumps([{
            'Id': 'sha256:config', 'Os': 'linux', 'Architecture': 'amd64',
            'RepoDigests': ['registry/metrics@sha256:other', env.metrics_config['image']]}])
        env.cluster_config = {'nodes': [{'role': 'control-plane', 'name': 'cp'}],
                              'images': {'helper': 'helper:1'}}
        env.control_plane = {'controlRequests': {'cpu': '100m', 'memory': '128Mi'},
                             'controlQuotaName': 'quota'}
        deployment = {'kind': 'Deployment', 'metadata': {'name': 'metrics-server'},
                      'spec': {'template': {'spec': {'containers': [
                          {'resources': {}, 'args': ['--metric-resolution=60s']} ]}}}}
        env.cluster.render_manifest.return_value = [deployment]
        env.cluster.get_optional.return_value = None
        with patch('cli.commands.deploy.images.sha256_file', return_value='locked'), \
             patch('cli.commands.deploy.deploy.setup_b2_contract'):
            setup_lab(env)
        env.cluster.render_manifest.assert_called_once_with(Path('metrics.yaml'))
        self.assertEqual(env.cluster.apply.call_args_list[0].args[0], [deployment])
        pod = deployment['spec']['template']['spec']
        self.assertEqual(pod['nodeSelector'], {'kubernetes.io/hostname': 'cp'})
        local = 'retail-course/metrics-server:1-123456789abc'
        env.docker_run.assert_called_with('tag', env.metrics_config['image'], local)
        env.kind_load.assert_called_once_with([local], nodes=['cp'])
        self.assertEqual(pod['containers'][0]['image'], local)
        self.assertEqual(pod['containers'][0]['imagePullPolicy'], 'Never')
        self.assertEqual(pod['containers'][0]['args'],
                         ['--metric-resolution=15s', '--kubelet-insecure-tls'])
