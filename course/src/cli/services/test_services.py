"""验证渲染商城清单只调用本地命令，并保留调用记录。"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from lib.kubernetes import Cluster


class RenderTest(unittest.TestCase):
    def test_local_render_traces_both_commands_without_applying(self):
        with tempfile.TemporaryDirectory() as tmp:
            kubeconfig = Path(tmp) / 'kubeconfig'
            kubeconfig.touch()
            trace = Mock()
            cluster = Cluster(kubeconfig=kubeconfig, context='test', trace=trace)
            responses = [Mock(returncode=0, stdout='rendered yaml', stderr=''),
                         Mock(returncode=0, stdout='{"kind":"List","items":[{"kind":"Namespace"}]}', stderr='')]
            with patch('lib.kubernetes.client.subprocess.run', side_effect=responses) as run:
                self.assertEqual(cluster.render_kustomize(Path('overlay')), [{'kind': 'Namespace'}])
            self.assertEqual(trace.call_count, 2)
            self.assertIn('--dry-run=client', run.call_args_list[1].args[0])
            self.assertEqual(run.call_args_list[1].kwargs['input'], 'rendered yaml')
