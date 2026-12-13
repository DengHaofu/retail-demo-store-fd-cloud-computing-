"""Exercise the lab setup call path without a cluster."""
import json
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from . import DeploymentError, command_run
from .deploy import setup_lab
from .images import prepare_metrics


class ImageStoreTests(unittest.TestCase):
    def test_classic_store_rejected_before_mutation(self):
        with patch('cli.commands.deploy.Environment') as factory:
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
        with patch('cli.commands.deploy.Environment') as factory:
            for command in ('status', 'stop'):
                self.assertTrue(command_run(command, lambda env: True))
            factory.return_value.docker_run.assert_not_called()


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
