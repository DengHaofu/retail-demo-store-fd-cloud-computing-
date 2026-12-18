"""adapters 的离线测试：假 API 与假 /metrics 文本；不访问集群。"""
from datetime import datetime, timedelta, timezone
import io
import json
import unittest

from autoscaler.adapters import (ClusterMetricsReader, ClusterResourceReader, KubeView, ScaleExecutor,
                                 StdoutRecorder, default_request)
from autoscaler.ports import PodTarget

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
NS = "retail-dev"
POD_METRICS = f"/apis/metrics.k8s.io/v1beta1/namespaces/{NS}/pods"


def deployment(name, replicas, cpu="256m", memory="256Mi"):
    return {"metadata": {"name": name}, "spec": {
        "replicas": replicas,
        "selector": {"matchLabels": {"app.kubernetes.io/name": name, "app.kubernetes.io/component": "service"}},
        "template": {"spec": {"containers": [{"name": name, "resources": {"requests": {"cpu": cpu, "memory": memory}}}]}}}}


def pod(name, service, *, uid=None, node="w1", ip="10.0.0.1", ready=True, phase="Running",
        terminating=False, cpu="256m", memory="256Mi", namespace=NS):
    meta = {"name": name, "uid": uid or f"uid-{name}", "namespace": namespace,
            "labels": {"app.kubernetes.io/name": service, "app.kubernetes.io/component": "service"}}
    if terminating:
        meta["deletionTimestamp"] = "2026-12-13T11:59:00Z"
    return {"metadata": meta,
            "spec": {"nodeName": node, "containers": [{"resources": {"requests": {"cpu": cpu, "memory": memory}}}]},
            "status": {"phase": phase, "podIP": ip,
                       "conditions": [{"type": "Ready", "status": "True" if ready else "False"}]}}


def node(name, cpu="1800m", memory="2560Mi", control_plane=False):
    labels = {"node-role.kubernetes.io/control-plane": ""} if control_plane else {}
    return {"metadata": {"name": name, "labels": labels}, "spec": {},
            "status": {"allocatable": {"cpu": cpu, "memory": memory},
                       "conditions": [{"type": "Ready", "status": "True"}]}}


class FakeApi:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, path, method="GET", body=None):
        self.calls.append((method, path, body))
        key = path.split("?", 1)[0]
        if key not in self.routes:
            raise RuntimeError(f"404 {path}")
        value = self.routes[key]
        return value(body) if callable(value) else value


class MetricsReaderTest(unittest.TestCase):
    def setUp(self):
        self.counter = {"10.0.0.1": 100.0}
        self.targets = {"catalog": (PodTarget("catalog-a", "uid-a", "10.0.0.1", True, 1),)}
        self.api = FakeApi({
            POD_METRICS: {"items": [
                {"metadata": {"name": "catalog-a"}, "timestamp": NOW.isoformat(), "window": "15.2s",
                 "containers": [{"usage": {"cpu": "120m", "memory": "100Mi"}}]}]},
        })

        def fetch(url, timeout):
            ip = url.split("//", 1)[1].split(":", 1)[0]
            return ('# TYPE gin_requests_total counter\n'
                    f'gin_requests_total{{method="GET",url="/catalog/products"}} {self.counter[ip]}\n'
                    f'gin_requests_total{{method="GET",url="/health"}} {self.counter[ip] * 2}\n'
                    f'gin_requests_total{{method="GET",url="/metrics"}} {self.counter[ip] * 3}\n')

        self.reader = ClusterMetricsReader(KubeView(self.api, NS), fetch=fetch)

    def test_first_window_invalid_then_qps(self):
        first = self.reader.read(self.targets, at=NOW)["catalog"]
        self.assertFalse(first["qps"]["valid"])
        self.assertIn("first window", first["qps"]["reason"])
        self.assertTrue(first["cpu"]["valid"])
        self.assertEqual(first["cpu"]["value"], 120.0)
        self.counter["10.0.0.1"] = 400.0
        second = self.reader.read(self.targets, at=NOW + timedelta(seconds=15))["catalog"]
        self.assertTrue(second["qps"]["valid"])
        self.assertAlmostEqual(second["qps"]["value"], 20.0)  # (400-100)/15; /health excluded

    def test_replacement_uid_resets_qps_and_rejects_old_cpu(self):
        row = self.api.routes[POD_METRICS]["items"][0]
        row["metadata"]["uid"] = "uid-a"
        self.reader.read(self.targets, at=NOW)
        self.targets["catalog"] = (PodTarget("catalog-a", "uid-new", "10.0.0.1", True, 1),)
        self.counter["10.0.0.1"] += 150
        replaced = self.reader.read(self.targets, at=NOW + timedelta(seconds=15))["catalog"]
        self.assertFalse(replaced["qps"]["valid"])
        self.assertFalse(replaced["cpu"]["valid"])
        self.assertIn("UID", replaced["cpu"]["reason"])

        row["metadata"]["uid"] = "uid-new"
        self.counter["10.0.0.1"] += 300
        recovered = self.reader.read(self.targets, at=NOW + timedelta(seconds=30))["catalog"]
        self.assertTrue(recovered["cpu"]["valid"])
        self.assertEqual(recovered["qps"]["value"], 20.0)

    def test_running_unready_counts_for_cpu_only(self):
        self.targets["catalog"] += (PodTarget("catalog-b", "uid-b", "10.0.0.2", False, 1),)
        rows = self.api.routes[POD_METRICS]["items"]
        rows.append({**rows[0], "metadata": {"name": "catalog-b"}})
        self.reader.read(self.targets, at=NOW)
        self.counter["10.0.0.1"] += 15
        metrics = self.reader.read(self.targets, at=NOW + timedelta(seconds=15))["catalog"]
        self.assertEqual(metrics["cpu"]["value"], 240)
        self.assertEqual(metrics["qps"]["value"], 1)
        self.assertEqual(self.api.calls, [("GET", POD_METRICS, None)] * 2)

    def test_counter_reset_is_invalid_not_zero(self):
        self.reader.read(self.targets, at=NOW)
        self.counter["10.0.0.1"] = 5.0
        second = self.reader.read(self.targets, at=NOW + timedelta(seconds=15))["catalog"]
        self.assertFalse(second["qps"]["valid"])
        self.assertIsNone(second["qps"]["value"])

    def test_carts_qps_includes_non_probe_requests_and_excludes_actuator(self):
        self.targets = {"carts": (PodTarget("carts-a", "uid-c", "10.0.0.1", True, 1),)}
        counter = "http_server_requests_seconds_count"
        samples = iter((
            f'{counter}{{uri="/carts/{{customerId}}/items",method="GET"}} 0 1000',
            f'{counter}{{uri="/carts/{{customerId}}/items",method="GET"}} 15 16000\n'
            f'{counter}{{uri="/carts/{{customerId}}/items",method="POST"}} 30\n'
            f'{counter}{{uri="/actuator/prometheus",method="GET"}} 999',
            f'{counter}{{uri="/actuator/health",method="GET"}} 999',
        ))
        self.reader.fetch = lambda url, timeout: next(samples)
        self.reader.read(self.targets, at=NOW)
        second = self.reader.read(self.targets, at=NOW + timedelta(seconds=15))["carts"]["qps"]
        self.assertTrue(second["valid"])
        self.assertEqual(second["value"], 3)
        missing = self.reader.read(self.targets, at=NOW + timedelta(seconds=30))["carts"]["qps"]
        self.assertFalse(missing["valid"])
        self.assertIsNone(missing["value"])

    def test_metrics_server_missing_pod_is_partial(self):
        self.api.routes[POD_METRICS] = {"items": []}
        cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
        self.assertFalse(cpu["valid"])
        self.assertIn("partial", cpu["reason"])

    def test_one_incomplete_pod_invalidates_cpu_but_not_qps(self):
        self.targets["catalog"] += (PodTarget("catalog-b", "uid-b", "10.0.0.2", True, 1),)
        self.counter["10.0.0.2"] = 15.0
        rows = self.api.routes[POD_METRICS]["items"]
        rows.append({**rows[0], "metadata": {"name": "catalog-b"}})
        self.reader.read(self.targets, at=NOW)
        for i, bad in enumerate(({"timestamp": None}, {"timestamp": "2026-12-13T12:00:00"},
                                 {"timestamp": "bad"}, {"containers": []},
                                 {"containers": [{"usage": {}}]}), start=1):
            with self.subTest(bad=bad):
                rows[1] = {**rows[0], "metadata": {"name": "catalog-b"}, **bad}
                sample = self.reader.read(self.targets, at=NOW + timedelta(seconds=15 * i))["catalog"]
                self.assertTrue(sample["qps"]["valid"])
                self.assertFalse(sample["cpu"]["valid"])
                self.assertIsNone(sample["cpu"]["value"])
                self.assertIn("catalog-b", sample["cpu"]["reason"])

    def test_no_timestamp_cannot_be_replaced_by_read_time(self):
        rows = self.api.routes[POD_METRICS]["items"]
        del rows[0]["timestamp"]
        cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
        self.assertFalse(cpu["valid"])
        self.assertIsNone(cpu["at"])

    def test_zero_cpu_is_valid_and_oldest_sample_supplies_its_window(self):
        self.targets["catalog"] += (PodTarget("catalog-b", "uid-b", "10.0.0.2", True, 1),)
        self.counter["10.0.0.2"] = 15.0
        rows = self.api.routes[POD_METRICS]["items"]
        stamp = (NOW - timedelta(seconds=30)).isoformat()
        rows.append({"metadata": {"name": "catalog-b"}, "timestamp": stamp,
                     "window": "12s", "containers": [{"usage": {"cpu": "0"}}]})
        cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
        self.assertTrue(cpu["valid"])
        self.assertEqual(cpu["value"], 120)
        self.assertEqual((cpu["at"], cpu["windowSeconds"]), (stamp, 12))

    def test_cpu_window_uses_metrics_api_duration_units(self):
        row = self.api.routes[POD_METRICS]["items"][0]
        for window, seconds in (("484ms", 0.484), ("15.2s", 15.2), ("1m2.5s", 62.5),
                                ("850µs", 0.00085), ("1h0m0s", 3600), ("700ns", 7e-7)):
            with self.subTest(window=window):
                row["window"] = window
                cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
                self.assertTrue(cpu["valid"])
                self.assertAlmostEqual(cpu["windowSeconds"], seconds)

    def test_unknown_window_does_not_invent_a_duration_or_discard_cpu(self):
        row = self.api.routes[POD_METRICS]["items"][0]
        for window in (None, "", "15s?", "invalid", "-1s"):
            with self.subTest(window=window):
                row["window"] = window
                cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
                self.assertTrue(cpu["valid"])
                self.assertEqual(cpu["value"], 120.0)
                self.assertIsNone(cpu["windowSeconds"])

    def test_metrics_api_down_is_invalid(self):
        del self.api.routes[POD_METRICS]
        cpu = self.reader.read(self.targets, at=NOW)["catalog"]["cpu"]
        self.assertFalse(cpu["valid"])
        self.assertIsNone(cpu["value"])


class ResourceReaderTest(unittest.TestCase):
    def test_budget_view(self):
        pods = [
            pod("catalog-a", "catalog", node="w1"),
            pod("catalog-b", "catalog", node="w2", terminating=True),
            pod("carts-a", "carts", node="w2", memory="512Mi"),
            pod("carts-b", "carts", node=None, ready=False, phase="Pending", memory="512Mi"),
            pod("ui-a", "ui", node="w1", cpu="128m", memory="128Mi"),
            pod("other", "catalog", node="w1", cpu="100m", memory="100Mi", namespace="kube-system"),
            pod("done", "catalog", node="w1", phase="Succeeded"),
        ]
        pods[3]["status"]["conditions"].append({"type": "PodScheduled", "status": "False",
                                                "reason": "Unschedulable", "message": "Insufficient cpu"})
        api = FakeApi({
            "/api/v1/nodes": {"items": [node("cp", control_plane=True), node("w1"), node("w2")]},
            "/api/v1/pods": {"items": pods},
            f"/api/v1/namespaces/{NS}/resourcequotas": {"items": [{
                "metadata": {"name": "retail-budget"},
                "spec": {"hard": {"requests.cpu": "3", "requests.memory": "4608Mi"}},
                "status": {"used": {"requests.cpu": "1152m", "requests.memory": "1664Mi"}}}]},
            f"/apis/apps/v1/namespaces/{NS}/deployments/catalog": deployment("catalog", 1),
            f"/apis/apps/v1/namespaces/{NS}/deployments/carts": deployment("carts", 2, memory="512Mi"),
        })
        observation = ClusterResourceReader(KubeView(api, NS), ["catalog", "carts"]).read()
        view = observation.resources

        self.assertEqual(observation.targets, {
            "catalog": (PodTarget("catalog-a", "uid-catalog-a", "10.0.0.1", True, 1),),
            "carts": (PodTarget("carts-a", "uid-carts-a", "10.0.0.1", True, 1),),
        })

        self.assertEqual(view["services"]["catalog"],
                         {"desired": 1, "created": 1, "scheduled": 1, "ready": 1, "terminating": 1,
                          "podCpuMilli": 256.0, "podMemoryMi": 256.0})
        self.assertEqual(view["services"]["carts"]["created"], 2)
        self.assertEqual(view["services"]["carts"]["scheduled"], 1)
        self.assertEqual(view["services"]["carts"]["podMemoryMi"], 512.0)
        nodes = {n["name"]: n for n in view["nodes"]}
        self.assertEqual(set(nodes), {"w1", "w2"})  # control plane excluded
        # w1: catalog-a 256 + ui 128 + kube-system 100 = 484 committed; target = 256
        self.assertAlmostEqual(nodes["w1"]["freeCpuMilli"], 1800 - 484)
        self.assertAlmostEqual(nodes["w1"]["targetCpuMilli"], 256)
        # w2: terminating catalog-b still holds its space
        self.assertAlmostEqual(nodes["w2"]["freeCpuMilli"], 1800 - 512)
        self.assertAlmostEqual(nodes["w2"]["targetMemoryMi"], 256 + 512)
        self.assertEqual(view["quota"]["hardCpuMilli"], 3000.0)
        self.assertAlmostEqual(view["quota"]["targetUsedCpuMilli"], 4 * 256)
        self.assertEqual(view["pending"][0]["pod"], "carts-b")
        self.assertEqual(view["pending"][0]["message"], "Insufficient cpu")

    def test_observation_is_detached_and_refreshes_every_cycle(self):
        pods = [pod("catalog-a", "catalog", ready=False)]
        api = FakeApi({
            "/api/v1/nodes": {"items": [node("w1")]},
            "/api/v1/pods": {"items": pods},
            f"/api/v1/namespaces/{NS}/resourcequotas": {"items": []},
            f"/apis/apps/v1/namespaces/{NS}/deployments/catalog": deployment("catalog", 1),
        })
        reader = ClusterResourceReader(KubeView(api, NS), ["catalog"])
        previous = reader.read()
        pods[0]["status"]["podIP"] = "10.0.0.2"
        pods[0]["metadata"]["deletionTimestamp"] = NOW.isoformat()
        current = reader.read()
        self.assertEqual(previous.targets["catalog"],
                         (PodTarget("catalog-a", "uid-catalog-a", "10.0.0.1", False, 1),))
        self.assertEqual(previous.resources["services"]["catalog"]["created"], 1)
        self.assertEqual(current.targets["catalog"], ())
        self.assertEqual(current.resources["services"]["catalog"]["created"], 0)
        self.assertEqual(current.resources["services"]["catalog"]["terminating"], 1)
        self.assertEqual(current.resources["nodes"][0]["targetCpuMilli"], 256)

    def test_missing_inventory_items_do_not_mean_an_empty_cluster(self):
        for payload in ({"kind": "PodList"}, {"items": None}, {"items": {}}):
            with self.subTest(payload=payload):
                api = FakeApi({"/api/v1/nodes": {"items": [node("w1")]}, "/api/v1/pods": payload})
                reader = ClusterResourceReader(KubeView(api, NS), ["catalog"])
                with self.assertRaisesRegex(ValueError, "/api/v1/pods"):
                    reader.read()

    def test_api_failure_raises(self):
        reader = ClusterResourceReader(KubeView(FakeApi({}), NS), ["catalog"])
        with self.assertRaises(RuntimeError):
            reader.read()


class ExecutorRecorderTest(unittest.TestCase):
    def test_scale_patch_and_allow_list(self):
        api = FakeApi({f"/apis/apps/v1/namespaces/{NS}/deployments/catalog/scale":
                       lambda body: {"spec": {"replicas": body["spec"]["replicas"]}, "status": {"replicas": 1}}})
        result = ScaleExecutor(KubeView(api, NS), ["catalog", "carts"]).apply({"catalog": 3, "orders": 5})
        self.assertEqual(result["catalog"]["status"], "accepted")
        self.assertEqual(result["catalog"]["statusReplicas"], 1)  # accepted != ready
        self.assertEqual(result["orders"]["status"], "failed")
        self.assertEqual(api.calls, [("PATCH", f"/apis/apps/v1/namespaces/{NS}/deployments/catalog/scale",
                                      {"spec": {"replicas": 3}})])

    def test_scale_failure_reported(self):
        result = ScaleExecutor(KubeView(FakeApi({}), NS), ["carts"]).apply({"carts": 2})
        self.assertEqual(result["carts"]["status"], "failed")

    def test_recorder_writes_one_json_line(self):
        stream = io.StringIO()
        StdoutRecorder(stream).append({"ts": NOW.isoformat(), "service": "catalog", "final": 2})
        lines = stream.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["final"], 2)


class TransportTimeoutTest(unittest.TestCase):
    """requestTimeoutSeconds reaches lib.kubernetes.incluster.request as `timeout`."""

    def test_default_request_passes_timeout_to_incluster(self):
        from unittest import mock
        calls = []

        def fake_request(path, method="GET", body=None, *, timeout=10):
            calls.append((path, method, timeout))
            return {"items": [], "spec": {"replicas": 2}, "status": {"replicas": 1}}

        with mock.patch("lib.kubernetes.incluster.request", fake_request):
            view = KubeView(default_request(3), NS)
            view.nodes()
            ScaleExecutor(view, ["carts"]).apply({"carts": 2})
        self.assertEqual([timeout for _, _, timeout in calls], [3.0, 3.0])
        self.assertEqual(calls[1][1], "PATCH")


if __name__ == "__main__":
    unittest.main()
