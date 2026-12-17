"""Offline coverage of kubectl manifest output formats."""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from .client import Cluster, KubernetesError


class PodCommandTests(unittest.TestCase):
    def setUp(self):
        self.cluster = object.__new__(Cluster)
        self.cluster.run = Mock(return_value="output")

    def test_exec_opens_stdin_only_when_supplied(self):
        for stdin, flags in [(None, []), ("", ["-i"]), ("script", ["-i"])]:
            with self.subTest(stdin=stdin):
                result = self.cluster.exec("ns", "pod/x", ["node"], timeout=20, stdin=stdin)
                self.assertEqual(result, "output")
                self.cluster.run.assert_called_with(
                    ["exec", *flags, "-n", "ns", "pod/x", "--", "node"], stdin=stdin, timeout=20)

    def test_logs_preserve_start_time(self):
        self.cluster.logs("ns", "pod", since_time="2026-12-18T00:00:00Z")
        self.cluster.run.assert_called_once_with(
            ["logs", "pod", "-n", "ns", "--since-time=2026-12-18T00:00:00Z"])

    def test_failure_keeps_full_streams_without_expanding_diagnostic(self):
        stderr = "prefix" + "x" * 2000
        failure = subprocess.CompletedProcess(["kubectl"], 1, stdout="partial", stderr=stderr)
        with (patch.object(Cluster, "base_args", return_value=["kubectl"]),
              patch.object(subprocess, "run", return_value=failure)):
            cluster = Cluster(kubeconfig=Path("test"), context="test")
            with self.assertRaises(KubernetesError) as caught:
                cluster.exec("ns", "pod/x", ["node"])
        self.assertNotIn("prefix", str(caught.exception))
        self.assertEqual((caught.exception.stdout, caught.exception.stderr), ("partial", stderr))

    def test_timeout_keeps_partial_output_bytes(self):
        timeout = subprocess.TimeoutExpired(["kubectl"], 1, output=b"partial", stderr=b"failed")
        with (patch.object(Cluster, "base_args", return_value=["kubectl"]),
              patch.object(subprocess, "run", side_effect=timeout)):
            cluster = Cluster(kubeconfig=Path("test"), context="test")
            with self.assertRaisesRegex(KubernetesError, "timed out") as caught:
                cluster.exec("ns", "pod/x", ["node"], timeout=1)
        self.assertEqual((caught.exception.stdout, caught.exception.stderr), ("partial", "failed"))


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
