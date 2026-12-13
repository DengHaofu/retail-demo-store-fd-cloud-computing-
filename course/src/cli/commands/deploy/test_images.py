"""Image skip decisions must match the digest-derived tag on every target worker."""
import json
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from .images import _node_images_ready, prepare
from . import DeploymentError


class PrepareImageTests(unittest.TestCase):
    source = 'registry.example/app:1'
    digest = 'registry.example/app@sha256:locked'

    def run_prepare(self, image_id, digests, *, old=True, present=True, platform='amd64'):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        binary = root / 'kind'
        binary.write_bytes(b'kind')
        lock = root / 'images.json'
        if old:
            lock.write_text(json.dumps({'images': [{'name': 'app', 'pullRef': self.digest,
                'imageId': 'sha256:config', 'localRef': 'retail-course/app:1-config'}]}))
        env = SimpleNamespace(kind_binary=binary, image_lock_path=lock,
            cluster_config={'kind': {'sha256': 'binary'}, 'docker': {'platform': 'linux/amd64'}},
            container_images=[{'name': 'app', 'image': self.source}],
            docker_run=Mock(), run_logged=Mock(), log=Mock(), kind_load=Mock(),
            save=Mock(side_effect=lambda name, value: value))
        self.env = env
        with patch('cli.commands.deploy.images.sha256_file', return_value='binary'), \
             patch('cli.commands.deploy.images.capabilities', return_value={}), \
             patch('cli.commands.deploy.images.require_archive_support'), \
             patch('cli.commands.deploy.images._present', return_value=present), \
             patch('cli.commands.deploy.images._pull') as pull_mock, \
             patch('cli.commands.deploy.images._inspect', return_value={
                 'Id': image_id, 'Os': 'linux', 'Architecture': platform, 'RepoDigests': digests}), \
             patch('cli.commands.deploy.images._node_images_ready', return_value=False):
            result = prepare(env)
            if not present:
                pull_mock.assert_called_once_with(env, self.digest if old else self.source)
        self.assertEqual(json.loads(lock.read_text()), result)
        env.kind_load.assert_called_once_with([result['images'][0]['localRef']])
        return result['images'][0]

    def test_storage_driver_id_change_preserves_registry_lock(self):
        """存储驱动改变 Id 语义时，锁文件与本地标签都不受影响。"""
        for image_id in ('sha256:config', 'sha256:index'):
            with self.subTest(image_id=image_id):
                result = self.run_prepare(image_id, [self.digest])
                self.assertEqual(result['pullRef'], self.digest)
                # 锁文件不再记录存储相关的 Id，标签由清单摘要派生。
                self.assertNotIn('imageId', result)
                self.assertEqual(result['localRef'], 'retail-course/app:1-locked')

    def test_locked_digest_is_selected_even_when_not_first(self):
        result = self.run_prepare('sha256:config', [
            'registry.example/app@sha256:other', self.digest])
        self.assertEqual(result['pullRef'], self.digest)

    def test_changed_or_missing_registry_digest_rejected_even_with_same_id(self):
        for digests in ([], ['registry.example/app@sha256:other'],
                        ['other.example/app@sha256:locked']):
            with self.subTest(digests=digests):
                with self.assertRaises(DeploymentError):
                    self.run_prepare('sha256:config', digests)
                self.env.docker_run.assert_not_called()
                self.env.kind_load.assert_not_called()
                self.assertEqual(json.loads(self.env.image_lock_path.read_text())['images'][0]['pullRef'], self.digest)

    def test_cache_miss_pulls_exact_locked_reference(self):
        self.run_prepare('sha256:index', [self.digest], present=False)

    def test_first_deploy_creates_lock(self):
        self.assertEqual(self.run_prepare('sha256:index', [self.digest], old=False)['pullRef'], self.digest)

    def test_wrong_platform_rejected_before_tag_or_import(self):
        with self.assertRaisesRegex(DeploymentError, 'platform'):
            self.run_prepare('sha256:index', [self.digest], platform='arm64')
        self.env.docker_run.assert_not_called()
        self.env.kind_load.assert_not_called()


class NodeImageTests(unittest.TestCase):
    def test_skip_requires_all_workers_and_locked_tag(self):
        """标签由清单摘要派生，因此"标签存在"即表示节点已有该摘要的内容。"""
        expected = [{'localRef': 'retail-course/app:locked'}]
        good = {'images': [{'repoTags': ['docker.io/retail-course/app:locked'], 'id': 'sha256:any'}]}
        for second, ready in ((good, True), ({'images': []}, False),
                              ({'images': [{'repoTags': ['docker.io/retail-course/app:old'],
                                            'id': 'sha256:any'}]}, False)):
            with self.subTest(second=second):
                env = SimpleNamespace(
                    cluster_config={'nodes': [{'name': 'cp', 'role': 'control-plane'},
                                              {'name': 'w1', 'role': 'worker'},
                                              {'name': 'w2', 'role': 'worker'}]},
                    docker_run=Mock(side_effect=[json.dumps(good), json.dumps(second)]))
                self.assertEqual(_node_images_ready(env, expected), ready)
                self.assertEqual([c.args[1] for c in env.docker_run.call_args_list], ['w1', 'w2'])

    def test_inspection_failure_does_not_skip_import(self):
        env = SimpleNamespace(cluster_config={'nodes': [{'name': 'w1', 'role': 'worker'}]},
                              docker_run=Mock(side_effect=DeploymentError('unavailable')))
        self.assertFalse(_node_images_ready(env, [{'localRef': 'app'}]))
