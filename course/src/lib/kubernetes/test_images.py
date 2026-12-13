"""Offline regression tests for Docker's partial multi-platform image store."""
import hashlib
import io
import json
import tarfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock

from .images import load_archive, pull, node_platform, require_archive_support, require_containerd


class ImageTransportTests(unittest.TestCase):
    def runners(self, *, api='1.48', save_error=None, load_error=None, driver='overlayfs'):
        self.archive = None

        def docker(*args, **kwargs):
            if args[0] == 'exec':
                return 'x86_64\n'
            if args[0] == 'version':
                return json.dumps({side: {'ApiVersion': api} for side in ('Client', 'Server')})
            if args[0] == 'info':
                status = [['Backing Filesystem', 'extfs']]
                if driver == 'overlayfs':
                    status.append(['driver-type', 'io.containerd.snapshotter.v1'])
                return json.dumps({'Driver': driver, 'DriverStatus': status})
            if args[:2] == ('context', 'show'):
                return 'desktop-linux'
            if args == ('image', 'save', '--help'):
                return '--platform'
            if args[:2] == ('image', 'save'):
                self.assertEqual(args[2:4], ('--platform', 'linux/amd64'))
                self.archive = Path(args[5])
                with tarfile.open(self.archive, 'w') as bundle:
                    for name, data in [('manifest.json', b'[{"Config":"config","RepoTags":["app:locked"]}]'),
                                       ('config', b'platform config')]:
                        member = tarfile.TarInfo(name)
                        member.size = len(data)
                        bundle.addfile(member, io.BytesIO(data))
                if save_error:
                    raise RuntimeError(save_error)
                return ''
            self.fail(f'Unexpected Docker command: {args}')

        def kind(*args, **kwargs):
            if args == ('version',):
                return 'kind v0.33.0'
            self.assertEqual(args[:2], ('load', 'image-archive'))
            self.assertTrue(Path(args[2]).is_file())
            self.assertEqual(args[-2:], ('--nodes', 'worker,worker2'))
            if load_error:
                raise RuntimeError(load_error)
            return ''
        return Mock(side_effect=docker), Mock(side_effect=kind)

    def load(self, docker, kind):
        record = Mock()
        configs = load_archive(docker, kind, ['app:locked'], 'test', ['worker', 'worker2'],
                               timeout=180, record=record)
        self.assertEqual(configs, {'app:locked': 'sha256:' + hashlib.sha256(b'platform config').hexdigest()})
        return record.call_args.args[0]

    def test_containerd_uses_single_platform_archive_and_cleanup(self):
        facts = self.load(*self.runners())
        self.assertEqual(facts['storageDriver'], 'overlayfs')
        self.assertFalse(self.archive.parent.exists())

    def test_classic_store_fails_before_export_or_import(self):
        docker, kind = self.runners(driver='overlay2')
        with self.assertRaisesRegex(RuntimeError, 'containerd image store required'):
            self.load(docker, kind)
        self.assertIsNone(self.archive)
        kind.assert_called_once_with('version')

    def test_unrecognized_driver_status_is_rejected(self):
        for status in (None, [], [['driver-type', 'other']], [['other', 'io.containerd.snapshotter.v1']]):
            with self.subTest(status=status), self.assertRaisesRegex(RuntimeError, 'containerd'):
                require_containerd(status)

    def test_old_api_fails_before_export_or_import(self):
        docker, kind = self.runners(api='1.47')
        with self.assertRaisesRegex(RuntimeError, 'API 1.48'):
            self.load(docker, kind)
        self.assertIsNone(self.archive)
        kind.assert_called_once_with('version')

    def test_missing_platform_content_cleans_partial_archive(self):
        docker, kind = self.runners(save_error='no suitable export target found')
        with self.assertRaisesRegex(RuntimeError, 'linux/amd64.*no suitable'):
            self.load(docker, kind)
        self.assertFalse(self.archive.parent.exists())
        kind.assert_called_once_with('version')

    def test_import_failure_cleans_archive(self):
        with self.assertRaisesRegex(RuntimeError, 'import failed'):
            self.load(*self.runners(load_error='import failed'))
        self.assertFalse(self.archive.parent.exists())

    def test_pull_retries_same_digest_and_preserves_error(self):
        ref = 'm.daocloud.io/image:tag@sha256:locked'
        for error in (RuntimeError('unexpected media type application/octet-stream'),
                      subprocess.TimeoutExpired(['docker', 'pull'], 600)):
            with self.subTest(error=error):
                docker, log = Mock(side_effect=error), Mock()
                with self.assertRaisesRegex(RuntimeError, 'Image pull blocked'):
                    pull(docker, ref, 'linux/amd64', timeout=600, log=log)
                self.assertEqual(docker.call_count, 3)
                self.assertEqual(log.call_count, 3)
                for call in docker.call_args_list:
                    self.assertEqual(call.args, ('pull', '--platform', 'linux/amd64', ref))

    def test_successful_retry_stops(self):
        docker = Mock(side_effect=[RuntimeError('temporary'), 'ok'])
        pull(docker, 'approved:tag', 'linux/amd64', timeout=600, log=Mock())
        self.assertEqual(docker.call_count, 2)

    def test_mixed_or_empty_nodes_fail(self):
        with self.assertRaisesRegex(RuntimeError, 'Mixed'):
            node_platform(Mock(side_effect=['x86_64', 'aarch64']), ['one', 'two'])
        with self.assertRaisesRegex(RuntimeError, 'at least one'):
            node_platform(Mock(), [])

    def test_old_cli_fails_even_with_new_server(self):
        with self.assertRaisesRegex(RuntimeError, 'CLI lacks'):
            require_archive_support({'version': {side: {'ApiVersion': '1.51'}
                                                for side in ('Client', 'Server')},
                                     'savePlatformSupported': False})


if __name__ == '__main__':
    unittest.main()
