"""Offline coverage of kubectl execution and output formats."""
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import ANY, Mock, patch

from . import Cluster, KubernetesError, read_resources, scale_deployment


def _success(data):
    return subprocess.CompletedProcess(["kubectl"], 0, stdout=json.dumps(data), stderr="")


class ClusterExecutionTests(unittest.TestCase):
    def setUp(self):
        self.process = self.enterContext(patch.object(subprocess, "run"))
        self.trace = Mock()
        self.connection = {"kubeconfig": Path(__file__), "context": "dev"}
        self.cluster = Cluster(**self.connection, request_timeout_seconds=7,
                               operation_timeout_seconds=45, trace=self.trace)

    def assert_execution(self, responses):
        prefix = ["kubectl", "--kubeconfig", str(Path(__file__)), "--context", "dev", "--request-timeout=7s"]
        self.assertEqual(self.process.call_count, len(responses))
        self.assertEqual(self.trace.call_count, len(responses))
        commands = []
        for call, trace, response in zip(self.process.call_args_list, self.trace.call_args_list, responses):
            args = call.args[0]
            self.assertEqual(args[:len(prefix)], prefix)
            self.assertEqual(call.kwargs["timeout"], 45)
            self.assertEqual(trace.args, (args, response.stdout, response.stderr, 0))
            commands.append(args[len(prefix):])
        return commands

    def assert_compatible(self, function, responses, expected, **kwargs):
        commands = [call.args[0] for call in self.process.call_args_list]
        self.process.reset_mock()
        self.process.side_effect = responses
        result = function(**self.connection, namespace="shop", timeout_seconds=7, **kwargs)
        self.assertEqual(result, expected)
        self.assertEqual([call.args[0] for call in self.process.call_args_list], commands)
        self.assertEqual([call.kwargs["timeout"] for call in self.process.call_args_list], [12] * len(commands))

    def test_scale_preserves_guard_and_kind_specific_results(self):
        for kind in ("Deployment", "StatefulSet"):
            with self.subTest(kind=kind):
                self.process.reset_mock()
                self.trace.reset_mock()
                responses = [_success({"spec": {"replicas": 2}}), _success({"metadata": {"resourceVersion": "9"}})]
                expected = {"requestAccepted": True, "desiredReplicas": 3, "resourceVersion": "9"}
                if kind == "Deployment":
                    responses.append(_success({"metadata": {"generation": 4}, "status": {
                        "observedGeneration": 4, "replicas": 3, "readyReplicas": 2}}))
                    expected.update(deployment="app", actualReplicas=3, readyReplicas=2, converged=False)
                else:
                    expected["workload"] = "app"
                self.process.side_effect = responses
                result = self.cluster.scale(kind, "app", 3, namespace="shop")
                self.assertEqual(result, expected)
                commands = self.assert_execution(responses)
                self.assertEqual(commands[1][0], "scale")
                self.assertEqual(commands[1][1].lower(), kind.lower())
                self.assertIn("--replicas=3", commands[1])
                self.assertIn("--current-replicas=2", commands[1])
                if kind == "Deployment":
                    self.assert_compatible(scale_deployment, responses, expected, deployment="app", replicas=3)

    def test_snapshot_preserves_resources_and_normalized_totals(self):
        node = {"metadata": {"name": "n"}, "status": {"allocatable": {"cpu": "2", "memory": "1Gi"}}}
        pod = {"spec": {"nodeName": "n", "containers": [{"resources": {
            "requests": {"cpu": "1", "memory": "1Mi"}}}]}, "status": {"phase": "Running"}}
        resources = {"nodes": [node], "pods": [pod], "deployments": [{"name": "a"}, {"name": "b"}],
                     "namespaceQuotas": ["quota"], "replicaSets": ["rs"], "events": ["event"]}
        responses = [_success({"items": items}) for items in resources.values()]
        self.process.side_effect = responses
        result = self.cluster.read_resources(namespace="shop", deployments=["a", "b"])
        commands = self.assert_execution(responses)
        self.assertIn(["get", "pods", "-A", "-o", "json"], commands)
        self.assertIn(["get", "deployments", "a", "b", "-n", "shop", "-o", "json"], commands)
        expected = {**resources, "context": "dev", "namespace": "shop", "observedAt": ANY, "nodeResources": [{
            "name": "n", "allocatableCpuMilli": "2000", "allocatableMemoryBytes": str(2**30),
            "committedCpuMilli": "1000", "committedMemoryBytes": str(2**20),
            "freeCpuMilli": "1000", "freeMemoryBytes": str(2**30 - 2**20),
        }]}
        self.assertEqual(result, expected)
        self.assert_compatible(read_resources, responses, expected, deployments=["a", "b"])

    def test_compatibility_functions_convert_timeouts(self):
        self.process.side_effect = subprocess.TimeoutExpired([], 12, stderr=b"partial")
        for function, kwargs in ((read_resources, {"deployments": ["app"]}),
                                 (scale_deployment, {"deployment": "app", "replicas": 1})):
            with self.subTest(function=function.__name__), self.assertRaises(KubernetesError) as caught:
                function(**self.connection, timeout_seconds=7, namespace="shop", **kwargs)
            self.assertEqual(caught.exception.stderr, "partial")

    def test_cannot_start_kubectl_is_traced_and_reported(self):
        self.process.side_effect = FileNotFoundError("missing executable")
        with self.assertRaisesRegex(KubernetesError, "missing executable"):
            self.cluster.scale("deployment", "app", 2, namespace="shop")
        self.trace.assert_called_once_with(self.process.call_args.args[0], "", "missing executable", -1)

    def test_failure_and_timeout_stop_and_trace_each_execution_once(self):
        operations = {
            "Deployment": lambda: self.cluster.scale("deployment", "app", 3, namespace="shop"),
            "StatefulSet": lambda: self.cluster.scale("statefulset", "app", 3, namespace="shop"),
            "snapshot": lambda: self.cluster.read_resources(namespace="shop", deployments=["app"]),
        }
        first = _success({"spec": {"replicas": 2}, "items": []})
        for label, operation in operations.items():
            for code, failure, message in (
                (1, subprocess.CompletedProcess([], 1, stdout="partial", stderr="failed"), "failed"),
                (-1, subprocess.TimeoutExpired([], 45, output=b"partial", stderr=b"failed"), "timed out"),
            ):
                with self.subTest(operation=label, code=code):
                    self.process.reset_mock()
                    self.trace.reset_mock()
                    self.process.side_effect = [first, failure]
                    with self.assertRaisesRegex(KubernetesError, message) as caught:
                        operation()
                    self.assertEqual((caught.exception.stdout, caught.exception.stderr), ("partial", "failed"))
                    self.assertEqual(self.process.call_count, 2)
                    self.assertEqual(self.trace.call_count, 2)
                    one, two = self.trace.call_args_list
                    self.assertEqual(one.args, (self.process.call_args_list[0].args[0], first.stdout, "", 0))
                    self.assertEqual(two.args[:2], (self.process.call_args.args[0], "partial"))
                    self.assertIn("failed", two.args[2])
                    self.assertEqual(two.args[3], code)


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
