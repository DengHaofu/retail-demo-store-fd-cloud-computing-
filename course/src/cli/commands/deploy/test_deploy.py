"""Exercise the lab setup call path without a cluster."""
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from .deploy import setup_lab


class SetupLabTests(unittest.TestCase):
    def test_metrics_manifest_is_rendered_and_patched_before_apply(self):
        env = MagicMock()
        env.metrics_config = {
            'manifest': 'metrics.yaml', 'manifestSha256': 'locked',
            'image': 'metrics:1', 'version': '1', 'requests': {'cpu': '100m'},
            'resolutionSeconds': 15, 'insecureKubeletTls': True}
        env.resolve.return_value = Path('metrics.yaml')
        env.docker_run.return_value = '[{"Id":"sha256:config"}]'
        env.cluster_config = {'nodes': [{'role': 'control-plane', 'name': 'cp'}],
                              'images': {'helper': 'helper:1'}}
        env.control_plane = {'controlRequests': {'cpu': '100m', 'memory': '128Mi'},
                             'controlQuotaName': 'quota'}
        deployment = {'kind': 'Deployment', 'metadata': {'name': 'metrics-server'},
                      'spec': {'template': {'spec': {'containers': [
                          {'resources': {}, 'args': ['--metric-resolution=60s']} ]}}}}
        env.cluster.render_manifest.return_value = [deployment]
        env.cluster.get_optional.return_value = None
        with patch('cli.commands.deploy.deploy.images.prepare_metrics'), \
             patch('cli.commands.deploy.deploy.sha256_file', return_value='locked'), \
             patch('cli.commands.deploy.deploy.setup_b2_contract'):
            setup_lab(env)
        env.cluster.render_manifest.assert_called_once_with(Path('metrics.yaml'))
        self.assertEqual(env.cluster.apply.call_args_list[0].args[0], [deployment])
        pod = deployment['spec']['template']['spec']
        self.assertEqual(pod['nodeSelector'], {'kubernetes.io/hostname': 'cp'})
        self.assertEqual(pod['containers'][0]['image'], 'retail-course/metrics-server:1-config')
        self.assertEqual(pod['containers'][0]['args'],
                         ['--metric-resolution=15s', '--kubelet-insecure-tls'])
