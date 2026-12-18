"""用真实组装的控制器和假集群，核对多轮决策的资源与采样边界。"""
from datetime import timedelta
import unittest
from urllib.parse import urlsplit

from autoscaler.adapters.test_adapters import FakeApi, NOW, NS, deployment, node, pod
from autoscaler.runtime import build_controller, parse_config
from autoscaler.test_autoscaler import runtime_config
from autoscaler.test_controller import ListRecorder

PODS = "/api/v1/pods"
METRICS = f"/apis/metrics.k8s.io/v1beta1/namespaces/{NS}/pods"
DEPLOYMENTS = f"/apis/apps/v1/namespaces/{NS}/deployments"


def usage(name):
    return {"metadata": {"name": name}, "window": "15s",
            "containers": [{"usage": {"cpu": "10m"}}]}


class ObservationTest(unittest.TestCase):
    def setUp(self):
        config = runtime_config()
        config["namespace"] = NS
        config["policy"]["scaleDown"]["stabilizationSeconds"] = 0
        self.pods = [pod("catalog-a", "catalog"), pod("carts-a", "carts", ip="10.0.0.2")]
        self.samples = [usage("catalog-a"), usage("carts-a")]
        self.api = FakeApi({
            "/api/v1/nodes": {"items": [node("w1", cpu="4")]},
            PODS: lambda _: {"items": list(self.pods)},
            f"/api/v1/namespaces/{NS}/resourcequotas": {"items": []},
            f"{DEPLOYMENTS}/catalog": deployment("catalog", 1),
            f"{DEPLOYMENTS}/carts": deployment("carts", 1),
            METRICS: {"items": self.samples},
        })
        self.fetched = []
        self.total = 100
        self.recorder = ListRecorder()
        self.controller = build_controller(parse_config(config), request=self.api,
                                           fetch=self.fetch, recorder=self.recorder)

    def fetch(self, url, timeout):
        self.fetched.append(urlsplit(url).hostname)
        return (f'gin_requests_total{{url="/catalog/products"}} {self.total}\n'
                f'http_server_requests_seconds_count{{uri="/carts/items"}} {self.total}\n')

    def cycle(self, seconds):
        self.api.calls.clear()
        self.fetched.clear()
        now = NOW + timedelta(seconds=seconds)
        for sample in self.samples:
            sample["timestamp"] = now.isoformat()
        result = self.controller.reconcile(now=now)
        self.assertTrue(result["ok"], result)
        return result["services"]["catalog"]

    def test_one_inventory_per_cycle_even_when_a_pod_appears_during_sampling(self):
        catalog = self.pods.pop(0)
        other = pod("catalog-worker", "catalog")
        other["metadata"]["labels"]["app.kubernetes.io/component"] = "worker"
        self.pods.extend([other, pod("foreign", "catalog", namespace="other"),
                          pod("leaving", "catalog", terminating=True)])

        def metrics_after_arrival(_):
            self.pods.append(catalog)
            self.api.routes[METRICS] = {"items": self.samples}
            return self.api.routes[METRICS]

        self.api.routes[METRICS] = metrics_after_arrival
        expected = [("GET", path, None) for path in self.api.routes]
        first = self.cycle(0)
        self.assertCountEqual(self.api.calls, expected)
        self.assertEqual(self.fetched, ["10.0.0.2"])
        self.assertEqual((first["created"], first["ready"], first["terminating"]), (0, 0, 1))
        self.assertFalse(first["signals"]["cpu"]["valid"])

        second = self.cycle(15)
        self.assertCountEqual(self.api.calls, expected)
        self.assertCountEqual(self.fetched, ["10.0.0.1", "10.0.0.2"])
        self.assertEqual((second["created"], second["ready"]), (1, 1))
        self.assertEqual(second["signals"]["cpu"]["value"], 10)

    def test_replaced_uid_cannot_inherit_counters_or_old_cpu(self):
        self.cycle(0)
        self.total += 15
        self.assertEqual(self.cycle(15)["signals"]["qps"]["value"], 1)

        self.samples[0]["metadata"]["uid"] = self.pods[0]["metadata"]["uid"]
        self.pods[0] = pod("catalog-a", "catalog", uid="replacement")
        self.total += 15
        signals = self.cycle(30)["signals"]
        self.assertFalse(signals["qps"]["valid"])
        self.assertFalse(signals["cpu"]["valid"])

    def test_resource_failure_stops_before_metrics_and_writes(self):
        self.cycle(0)
        self.api.calls.clear()
        self.fetched.clear()
        self.recorder.records.clear()
        del self.api.routes[f"{DEPLOYMENTS}/carts"]
        result = self.controller.reconcile(now=NOW + timedelta(seconds=15))
        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "observe-resources")
        self.assertCountEqual([(r["kind"], r["service"]) for r in self.recorder.records],
                              [("cycle-error", "catalog"), ("cycle-error", "carts")])
        self.assertFalse(self.fetched)
        self.assertTrue(all(method == "GET" and path != METRICS for method, path, _ in self.api.calls))

    def test_missing_cpu_blocks_scale_down_until_recovery(self):
        path = f"{DEPLOYMENTS}/catalog"
        self.api.routes[path] = deployment("catalog", 2)
        self.api.routes[path + "/scale"] = lambda body: body
        self.pods.append(pod("catalog-b", "catalog", ip="10.0.0.3"))
        self.samples.append(usage("catalog-b"))
        self.cycle(0)

        missing = self.samples.pop()
        held = self.cycle(15)
        self.assertEqual(held["signals"]["qps"]["value"], 0)
        self.assertFalse(held["signals"]["cpu"]["valid"])
        self.assertEqual(held["final"], 2)
        self.assertTrue(all(method == "GET" for method, _, _ in self.api.calls))

        self.samples.append(missing)
        self.assertEqual(self.cycle(30)["final"], 1)
        self.assertEqual([call for call in self.api.calls if call[0] == "PATCH"],
                         [("PATCH", path + "/scale", {"spec": {"replicas": 1}})])
