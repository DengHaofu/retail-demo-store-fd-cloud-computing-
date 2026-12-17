"""服务契约的离线验证：配置无副作用、实时模式与部署阶段隔离。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from lib.config import ConfigError
from lib.kubernetes import Cluster
from cli.services import ServiceError
from cli.services.settings import ProjectSettings
from cli.services.state import read_control_mode, business_deployments
from cli.services.state import status_mode


class SettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.index = self.root / 'index.json'
        self.index.write_text(json.dumps({
            'clusterConfig': 'absent-cluster.json', 'localConfig': 'absent-local.json',
            'retail': {'overlay': 'overlay'}, 'lab': {},
            'control': {'targets': 'targets.json'}}), encoding='utf-8')

    def test_loading_index_is_lazy_and_has_no_runtime_side_effects(self):
        before = sorted(self.root.rglob('*'))
        with patch('subprocess.run', side_effect=AssertionError('network/process access')):
            settings = ProjectSettings(self.index)
            self.assertEqual(settings.overlay, self.root / 'overlay')
        self.assertEqual(sorted(self.root.rglob('*')), before)
        with self.assertRaises(ConfigError):
            _ = settings.cluster_config

    def test_missing_index_and_missing_keys_are_explicit(self):
        with self.assertRaises(ConfigError):
            ProjectSettings(self.root / 'missing.json')
        self.index.write_text('{}', encoding='utf-8')
        with self.assertRaisesRegex(ConfigError, 'clusterConfig'):
            ProjectSettings(self.index)

    def test_targets_reject_invalid_types_and_duplicates(self):
        for services in ([], 'carts', [1], ['carts', 'carts']):
            with self.subTest(services=services):
                (self.root / 'targets.json').write_text(json.dumps({'services': services}), encoding='utf-8')
                with self.assertRaises(ServiceError):
                    _ = ProjectSettings(self.index).targets

    def test_bad_path_is_not_coerced_into_a_filename(self):
        with self.assertRaises(ServiceError):
            ProjectSettings(self.index).resolve(None)


class StateTest(unittest.TestCase):
    def cluster(self, *, exists=True, active=False, pods=False, targets=()):
        cluster = Mock()
        def optional(kind, *args, **kwargs):
            if kind == 'namespace':
                return {'metadata': {}} if exists else None
            return {'spec': {'replicas': int(active)}} if active or pods else None
        cluster.get_optional.side_effect = optional
        cluster.get.return_value = {'items': [
            {'spec': {'scaleTargetRef': {'name': name}}} for name in targets]}
        cluster.workload_pods.return_value = [{}] if pods else []
        return cluster

    def test_control_modes(self):
        for expected, args in (
            ('missing', {'exists': False}), ('fixed', {}),
            ('autoscaler', {'active': True}), ('autoscaler', {'pods': True}),
            ('hpa', {'targets': ('catalog', 'carts')}),
            ('CONFLICT', {'targets': ('catalog',)}),
            ('CONFLICT', {'active': True, 'targets': ('catalog', 'carts')})):
            with self.subTest(expected=expected, args=args):
                self.assertEqual(read_control_mode(self.cluster(**args), 'ns', 'control', 'controller',
                                                   ['catalog', 'carts']), expected)

    def test_deployment_failure_phase_is_preserved(self):
        for phase in ('restoring', 'restore-failed', 'switch-failed'):
            self.assertEqual(status_mode("fixed", {"phase": phase}), phase)
            self.assertEqual(status_mode("hpa", {"phase": phase}), "hpa")

    def test_business_services_use_template_labels(self):
        cluster = self.cluster()
        service = {'metadata': {'name': 'catalog'}, 'spec': {'template': {'metadata': {
            'labels': {'app.kubernetes.io/component': 'service'}}}}}
        cluster.get.return_value = {'items': [service, {'metadata': {'name': 'redis'}}]}
        self.assertEqual(business_deployments(cluster, 'ns'), [service])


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
