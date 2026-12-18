"""验证项目配置按需加载，并拒绝无效的配置项。"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from lib.config import ConfigError

from .. import ServiceError
from .settings import ProjectSettings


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
