"""Image skip decisions must match the digest-derived tag on every target worker."""
import json
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cli.services.settings import ProjectSettings

from .images import _node_images_ready, _pull, prepare_images, prepare_metrics, verify_running_images
from . import ServiceError as DeploymentError


class PrepareImageTests(unittest.TestCase):
    source = 'registry.example/app:1'
    digest = 'registry.example/app@sha256:locked'

    def test_only_autoscaler_prepares_the_separate_controller_image(self):
        tools = Mock(control_plane={"controller": {"manifest": "controller.yaml"}})
        with (patch("cli.services.images.locked_images", side_effect=lambda _: {"images": []}),
              patch("cli.services.controller_image.prepare", return_value={"localRef": "b2"}) as prepare):
            for mode in ("fixed", "hpa"):
                self.assertEqual(prepare_images(tools, mode=mode, reuse_retail=True), {"images": []})
            prepare.assert_not_called()
            result = prepare_images(tools, mode="autoscaler", reuse_retail=True)
        prepare.assert_called_once_with(tools, tools.control_plane["controller"])
        self.assertEqual(result, {"images": [], "controller": {"localRef": "b2"}})

    def run_prepare(self, image_id, digests, *, old=True, present=True, platform='amd64',
                    source=None, after=True, previous=None, check_lease=None):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        binary = root / 'kind'
        binary.write_bytes(b'kind')
        lock = root / 'images.json'
        if old:
            lock.write_text(json.dumps({'images': [previous or {'name': 'app', 'pullRef': self.digest,
                'imageId': 'sha256:config', 'localRef': 'retail-course/app:1-config'}]}))
        env = SimpleNamespace(kind_binary=binary, image_lock_path=lock,
            cluster_config={'kind': {'sha256': 'binary'}, 'docker': {'platform': 'linux/amd64'}},
            container_images=[{'name': 'app', 'image': source or self.source}],
            docker_run=Mock(), run_logged=Mock(), log=Mock(), kind_load=Mock(),
            save=Mock(side_effect=lambda name, value: value), check_lease=check_lease or Mock())
        self.env = env
        env.kind_load.return_value = {'retail-course/app:1-locked': 'sha256:' + 'a' * 64}
        with patch('cli.services.images.sha256_file', return_value='binary'), \
             patch('cli.services.images.capabilities', return_value={}), \
             patch('cli.services.images.require_archive_support'), \
             patch('cli.services.images._present', return_value=present), \
             patch('cli.services.images._pull') as pull_mock, \
             patch('cli.services.images._inspect', return_value={
                 'Id': image_id, 'Os': 'linux', 'Architecture': platform, 'RepoDigests': digests}), \
             patch('cli.services.images._node_images_ready', side_effect=[False, after]):
            result = prepare_images(env)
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
                self.assertEqual(result['sourceRef'], self.source)
                self.assertEqual(result['configDigest'], 'sha256:' + 'a' * 64)

    def test_source_drift_rejected_before_tag_or_import(self):
        for source in ('registry.example/app:2', 'registry.example/app:1@sha256:other',
                       'elsewhere/app:1'):
            with self.subTest(source=source), self.assertRaises(DeploymentError):
                self.run_prepare('sha256:id', [self.digest], source=source)
            self.env.docker_run.assert_not_called()
            self.env.kind_load.assert_not_called()

    def test_failed_import_verification_preserves_previous_lock(self):
        with self.assertRaisesRegex(DeploymentError, 'after import'):
            self.run_prepare('sha256:id', [self.digest], after=False)
        self.assertIn('imageId', json.loads(self.env.image_lock_path.read_text())['images'][0])

    def test_lost_lease_blocks_each_remaining_image_write(self):
        def check():
            if stage == 'tag' or (stage == 'import' and self.env.docker_run.called) or self.env.kind_load.called:
                raise DeploymentError('lease lost')

        for stage in ('tag', 'import', 'lock'):
            with self.subTest(stage=stage), self.assertRaisesRegex(DeploymentError, 'lease lost'):
                self.run_prepare('sha256:id', [self.digest], check_lease=check)
            self.assertEqual(self.env.docker_run.called, stage != 'tag')
            self.assertEqual(self.env.kind_load.called, stage == 'lock')
            self.assertIn('imageId', json.loads(self.env.image_lock_path.read_text())['images'][0])

    def test_lease_lost_during_pull_prevents_docker_retries(self):
        tools = Mock(cluster_config={'docker': {'platform': 'linux/amd64'}})

        def fail(*a, **kw):
            tools.check_lease.side_effect = DeploymentError('lease lost')
            raise TimeoutError('registry timeout')

        tools.docker_run.side_effect = fail
        with self.assertRaisesRegex(DeploymentError, 'lease lost'):
            _pull(tools, self.digest)
        tools.docker_run.assert_called_once()

    def test_lease_lost_after_metrics_tag_prevents_node_import(self):
        settings = ProjectSettings()
        tools = Mock(metrics_config=settings.metrics_config, resolve=settings.resolve,
                     cluster_config=settings.cluster_config)

        def docker(*args):
            if args[0] == 'tag':
                tools.check_lease.side_effect = DeploymentError('lease lost')
                return ''
            return json.dumps([{'Os': 'linux', 'Architecture': 'amd64',
                                'RepoDigests': [settings.metrics_config['image']]}])

        tools.docker_run.side_effect = docker
        with self.assertRaisesRegex(DeploymentError, 'lease lost'):
            prepare_metrics(tools)
        tools.kind_load.assert_not_called()

    def test_current_lock_rejects_relabel_and_wrong_archive_config(self):
        current = self.run_prepare('sha256:index', [self.digest])
        with self.assertRaisesRegex(DeploymentError, 'source changed'):
            self.run_prepare('sha256:index', [self.digest], source='registry.example/app:2', previous=current)
        self.env.docker_run.assert_not_called()
        self.env.kind_load.assert_not_called()
        current['configDigest'] = 'sha256:' + 'b' * 64
        with self.assertRaisesRegex(DeploymentError, 'Archive config digest'):
            self.run_prepare('sha256:index', [self.digest], previous=current)
        self.assertEqual(json.loads(self.env.image_lock_path.read_bytes())['images'], [current])

    def test_reordered_manifest_does_not_rewrite_lock_or_reimport(self):
        settings = ProjectSettings()
        lock = settings.image_lock_path
        expected = json.loads(lock.read_bytes())['images']
        self.assertEqual([i['name'] for i in expected], sorted(i['name'] for i in expected))
        env = Mock(kind_binary=lock, image_lock_path=lock, cluster_config={
            'kind': {'sha256': 'binary'}, 'docker': {'platform': 'linux/amd64'}})
        env.container_images = [{'name': i['name'], 'image': i['sourceRef']} for i in reversed(expected)]
        env.save.side_effect = lambda name, value: value
        with patch('cli.services.images.sha256_file', return_value='binary'), \
             patch('cli.services.images.capabilities', return_value={}), \
             patch('cli.services.images.require_archive_support'), \
             patch('cli.services.images._inspect', side_effect=lambda env, ref: {
                 'Os': 'linux', 'Architecture': 'amd64', 'RepoDigests': [ref]}), \
             patch('cli.services.images._node_images_ready', return_value=True), \
             patch('cli.services.images.write_json_atomic') as write:
            self.assertEqual(prepare_images(env)['images'], expected)
        write.assert_not_called()
        env.kind_load.assert_not_called()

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
    def test_skip_requires_all_workers_and_matching_config_digest(self):
        expected = [{'localRef': 'retail-course/app:locked', 'configDigest': 'sha256:' + 'a'*64}]
        good = {'images': [{'repoTags': ['docker.io/retail-course/app:locked'], 'id': expected[0]['configDigest']}]}
        for second, ready in ((good, True), ({'images': []}, False),
                              ({'images': [dict(good['images'][0], id='sha256:wrong')]}, False),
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
        self.assertFalse(_node_images_ready(env, [{'localRef': 'app', 'configDigest': 'sha256:'+'a'*64}]))
        env.docker_run.assert_called_once()

    def test_running_pod_must_resolve_to_the_locked_config(self):
        image = {'name': 'app', 'localRef': 'retail-course/app:1-locked', 'configDigest': 'sha256:'+'a'*64}
        row = {'id': image['configDigest'], 'repoTags': ['docker.io/'+image['localRef']],
               'repoDigests': ['import@sha256:node']}
        env = SimpleNamespace(docker_run=Mock(return_value=json.dumps({'images': [row]})))
        spec = {'containers': [{'name': 'app', 'image': image['localRef']}], 'nodeName': 'w'}
        workload = {'spec': {'template': {'spec': spec}}}
        status = {'name': 'app', 'imageID': 'import@sha256:node'}
        pod = {'spec': spec, 'status': {'containerStatuses': [status]}}
        verify_running_images(env, [image], [workload], [pod])
        status['imageID'] = 'sha256:stale'
        with self.assertRaises(DeploymentError):
            verify_running_images(env, [image], [workload], [pod])
        status['imageID'] = row['id']
        spec['containers'][0]['image'] = 'stale:1'
        with self.assertRaises(DeploymentError):
            verify_running_images(env, [image], [workload], [pod])
