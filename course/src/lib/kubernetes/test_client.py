"""Offline coverage of kubectl manifest output formats."""
import json
import unittest
from pathlib import Path
from unittest.mock import Mock

from .client import Cluster


class RenderManifestTests(unittest.TestCase):
    def test_single_list_and_concatenated_objects(self):
        objects = [{'kind': 'Service', 'metadata': {'name': 'metrics'}},
                   {'kind': 'Deployment', 'metadata': {'name': 'metrics'}}]
        for output, expected in (
                (json.dumps(objects[0]), objects[:1]),
                (json.dumps({'kind': 'List', 'items': objects}), objects),
                ('\n'.join(map(json.dumps, objects)) + '\n', objects)):
            with self.subTest(output=output):
                cluster = object.__new__(Cluster)
                cluster.run = Mock(return_value=output)
                self.assertEqual(cluster.render_manifest(Path('metrics.yaml')), expected)
                cluster.run.assert_called_once_with([
                    'create', '--dry-run=client', '--validate=false',
                    '-f', 'metrics.yaml', '-o', 'json'], stdin=None)

    def test_kustomize_passes_yaml_to_same_parser(self):
        cluster = object.__new__(Cluster)
        cluster.run = Mock(side_effect=['kind: Service', '{"kind":"Service"}'])
        self.assertEqual(cluster.render_kustomize(Path('overlay')), [{'kind': 'Service'}])
        self.assertEqual(cluster.run.call_args.kwargs['stdin'], 'kind: Service')
