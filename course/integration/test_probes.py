"""离线验证平台验收探针，不访问集群。"""
import json
import shutil
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cli.services import ServiceError
from lib import metrics
from lib.kubernetes import Cluster, KubernetesError

from . import probes


class BudgetProbeTest(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock(spec=Cluster)
        self.cluster.create.side_effect = [KubernetesError("exceeded quota"), None]
        self.cluster.get_optional.return_value = None
        self.quota = {"hard": {"requests.cpu": "2"}, "used": {"requests.cpu": "500m"}}
        self.pending = {
            "metadata": {"uid": "pending-uid"},
            "status": {"phase": "Pending", "conditions": [
                {"reason": "Unschedulable", "message": "Insufficient cpu"},
            ]},
        }
        self.cluster.get.side_effect = [{"status": self.quota}, self.pending]
        self.cluster.wait_for.side_effect = lambda label, predicate, **kw: predicate()
        self.settings = SimpleNamespace(cluster_config={
            "images": {"helper": "probe-image"},
            "nodes": [{"name": "worker1", "role": "worker"}, {"name": "cp", "role": "control-plane"}],
        })
        self.catalog = SimpleNamespace(namespace="shop", business_services=["carts"],
                                       quota={"metadata": {"name": "shop-quota"}})
        self.cluster.read_resources.return_value = {"nodeResources": [
            {"name": "worker1", "freeCpuMilli": "750.5"}, {"name": "cp", "freeCpuMilli": "2500"},
        ]}
        self.save, self.check_write = Mock(), Mock()

    def probe(self):
        return probes.probe_budget(
            self.cluster, self.settings, self.catalog, check_write=self.check_write,
            on_pending=self.save,
        )

    def test_rejection_and_pending_use_distinct_probes_and_only_worker_capacity(self):
        self.assertEqual(self.probe(), {
            "quotaRejection": "exceeded quota", "pendingPodUid": "pending-uid", "pendingCpuRequestMilli": 752,
        })
        self.cluster.read_resources.assert_called_once_with(namespace="shop", deployments=["carts"])
        rejected, pending = [c.args[0] for c in self.cluster.create.call_args_list]
        self.assertEqual(rejected["spec"]["containers"][0]["resources"]["requests"]["cpu"], "2001m")
        self.assertEqual(pending["spec"]["containers"][0]["resources"]["requests"]["cpu"], "752m")
        self.assertNotEqual(rejected["metadata"]["name"], pending["metadata"]["name"])
        self.save.assert_called_once_with(self.pending)
        self.cluster.delete.assert_called_once_with("pod", pending["metadata"]["name"], namespace="shop", wait=True)

    def test_unexpected_admission_removes_only_the_rejected_probe(self):
        self.cluster.create.side_effect = None
        with self.assertRaisesRegex(AssertionError, "admitted unexpectedly"):
            self.probe()
        name = self.cluster.create.call_args.args[0]["metadata"]["name"]
        self.cluster.delete.assert_called_once_with("pod", name, namespace="shop")
        self.cluster.create.assert_called_once()

    def test_unrelated_error_does_not_count_as_quota_rejection(self):
        self.cluster.create.side_effect = KubernetesError("forbidden")
        with self.assertRaisesRegex(ServiceError, "quota admission"):
            self.probe()
        self.cluster.read_resources.assert_not_called()
        self.cluster.create.assert_called_once()
        self.cluster.delete.assert_not_called()

    def test_no_room_for_pending_probe_under_quota(self):
        self.quota["hard"]["requests.cpu"] = "1252m"
        with self.assertRaisesRegex(ServiceError, "No safe"):
            self.probe()
        self.cluster.create.assert_called_once()

    def test_conflicting_probe_is_not_overwritten_or_deleted(self):
        self.cluster.create.side_effect = [KubernetesError("exceeded quota"), KubernetesError("already exists")]
        with self.assertRaisesRegex(KubernetesError, "already exists"):
            self.probe()
        self.cluster.apply.assert_not_called()
        self.cluster.delete.assert_not_called()

    def test_pending_cleanup_error_preserves_timeout(self):
        self.cluster.wait_for.side_effect = KubernetesError("timeout")
        self.cluster.delete.side_effect = KubernetesError("cleanup failed")
        with self.assertRaisesRegex(KubernetesError, "timeout") as failed:
            self.probe()
        self.assertIn("cleanup failed", str(failed.exception.__notes__))

    def test_pending_timeout_still_cleans_up(self):
        self.cluster.wait_for.side_effect = KubernetesError("timeout")
        with self.assertRaisesRegex(KubernetesError, "timeout"):
            self.probe()
        self.save.assert_not_called()
        self.cluster.delete.assert_called_once()

    def test_lost_lease_skips_cleanup(self):
        def lose_lease(pod):
            self.check_write.side_effect = ServiceError("lease lost")

        self.save.side_effect = lose_lease
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.probe()
        self.cluster.delete.assert_not_called()


class WorkloadProbeTest(unittest.TestCase):
    def test_missing_backend_does_not_prove_a_restart(self):
        cluster = Mock(spec=Cluster)
        cluster.workload_pods.return_value = []
        with self.assertRaisesRegex(ServiceError, "No running backend"):
            probes.restart_backend(cluster, "shop", {"kind": "deployment", "workload": "db"}, check_write=Mock())
        cluster.run.assert_not_called()

    def test_restart_requires_nonempty_disjoint_pods_before_readiness(self):
        cluster = Mock(spec=Cluster)
        old, new = {"metadata": {"uid": "old"}}, {"metadata": {"uid": "new"}}
        cluster.workload_pods.side_effect = [[old], [], [old, new], [new], [new]]

        def wait_for(label, predicate, **kwargs):
            self.assertFalse(predicate())
            self.assertFalse(predicate())
            self.assertTrue(predicate())

        cluster.wait_for.side_effect = wait_for
        result = probes.restart_backend(
            cluster, "shop", {"kind": "statefulset", "workload": "orders-db"}, check_write=Mock(),
        )
        self.assertEqual(result, {"backend": "orders-db", "oldPodUids": ["old"], "newPodUids": ["new"]})
        cluster.wait_workload.assert_called_once_with("statefulset", "orders-db", namespace="shop", replicas=1)

    def test_snapshot_keeps_pending_pod_and_missing_hpa(self):
        cluster = Mock(spec=Cluster)
        cluster.get_optional.return_value = None
        cluster.get.return_value = {"spec": {"replicas": 1}}
        cluster.workload_pods.return_value = [{"metadata": {"uid": "p"}, "status": {"phase": "Pending"}}]
        row = probes.hpa_snapshot(cluster, "shop", "carts")
        self.assertEqual((row["desired"], row["actual"], row["ready"], row["hpa"]), (1, 0, 0, None))
        self.assertEqual(row["pods"], [{"uid": "p", "phase": "Pending", "conditions": []}])


class TrafficProbeTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock()
        self.tools = probes.ProbeTools(
            cluster=self.cluster, namespace="demo", forward=Mock(),
            save=Mock(), write_text=Mock(), check_lease=Mock(),
        )

    def test_observation_requires_two_different_active_ready_pods(self):
        live = {"metadata": {"uid": "a"}, "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
        other = {"metadata": {"uid": "b"}, "status": live["status"]}
        for pods in ([], [live], [live, live], [live, {"metadata": {"uid": "b"}}],
                     [live, {"metadata": {"uid": "b", "deletionTimestamp": "now"}, "status": live["status"]}]):
            self.cluster.workload_pods.return_value = pods
            with self.subTest(pods=pods), self.assertRaisesRegex(ServiceError, "two ready"):
                probes.ready_pair(self.tools, "catalog")
        self.cluster.workload_pods.return_value = [live, other]
        self.assertEqual(probes.ready_pair(self.tools, "catalog"), [live, other])

    def test_burst_rejects_invalid_count_before_exec(self):
        self.cluster.exec.return_value = '{"ok":100,"errors":0}'
        for count in (True, 0, -1, 2.5, "10"):
            with self.subTest(count=count), self.assertRaises(ServiceError):
                probes.burst(self.tools, "http://unused.invalid", count)
        self.cluster.exec.assert_not_called()

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_burst_requests_exact_count_with_fake_http(self):
        # 在本地执行真实脚本，替换 HTTP 模块，独立统计请求数。
        harness = """
        const [source, ...args] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        let calls = 0;
        const http = {get(url, options, cb) {
            calls++;
            setImmediate(() => cb({statusCode:200, resume(){}, on(event, done){done()}}));
            return {on(){}};
        }};
        require('vm').runInNewContext(source, {
            require: name => name === 'http' ? http : undefined, console, process:{argv:['node', ...args]}
        }, {timeout:2000});
        process.on('exit', () => console.error(calls));
        """

        def execute(namespace, executor, args):
            self.assertEqual(args[:2], ["node", "-e"])
            result = subprocess.run(["node", "-e", harness], input=json.dumps(args[2:]),
                                    capture_output=True, text=True, check=True, timeout=10)
            self.assertEqual(int(result.stderr), count)
            return result.stdout

        self.cluster.exec.side_effect = execute
        for count in (1, 10, 100):
            with self.subTest(count=count):
                result = probes.burst(self.tools, "http://unused.invalid", count)
                self.assertEqual(result, {"ok": count, "errors": 0})

    def test_metrics_count_returns_only_business_requests_and_keeps_original_text(self):
        pod = {"status": {"podIP": "10.0.0.3"}}
        catalog = ('# HELP gin_requests_total\n'
                   'gin_requests_total{path="/catalog/products"} 13\n'
                   'gin_requests_total{path="/catalog/products",method="POST"} 23\n'
                   'gin_requests_total{path="/health"} 5\n')
        carts = ('http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="GET"} 3\n'
                 'http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="POST"} 7\n'
                 'http_server_requests_seconds_count{uri="/carts/{customerId}/items"} 17\n'
                 'http_server_requests_seconds_count{uri="/health",method="GET"} 4\n')
        with patch.object(probes, "service_http", side_effect=[catalog, carts]) as read:
            self.assertEqual(probes.metrics_count(self.tools, pod, "catalog"), (13, catalog))
            self.assertEqual(probes.metrics_count(self.tools, pod, "carts"), (3, carts))
        self.assertEqual([call.args[1] for call in read.call_args_list],
                         ["http://10.0.0.3:8080/metrics", "http://10.0.0.3:8080/actuator/prometheus"])

    def test_catalog_probe_reads_sample_value_with_or_without_timestamp(self):
        pod = {"status": {"podIP": "10.0.0.3"}}
        for label in ("route", "url"):
            for timestamp in ("", " 1230000"):
                text = f'gin_requests_total{{method="GET",{label}="/catalog/products"}} 7' + timestamp
                with (self.subTest(label=label, timestamp=timestamp),
                      patch.object(probes, "service_http", return_value=text)):
                    self.assertEqual(probes.metrics_count(self.tools, pod, "catalog"), (7, text))

    def test_probe_counts_only_target_get_while_observation_counts_all_business(self):
        pod = {"metadata": {"uid": "p"}, "status": {"podIP": "10.0.0.3"}}
        catalog = ('gin_requests_total{method="GET",route="/catalog/products",code="200"} 7 1230000\n'
                   'gin_requests_total{method="GET",route="/catalog/products",code="500"} 2\n'
                   'gin_requests_total{method="POST",route="/catalog/products"} 4\n'
                   'gin_requests_total{method="GET",route="/catalog/products/:id"} 5\n'
                   'gin_requests_total{method="GET",route="/health",path="/catalog/products"} 100\n'
                   'gin_requests_total{method="GET",route="/metrics"} 200\n')
        carts = ('http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="GET"} 3 1230000\n'
                 'http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="POST"} 7\n'
                 'http_server_requests_seconds_count{uri="/carts/{customerId}/items/{id}",method="GET"} 2\n'
                 'http_server_requests_seconds_count{uri="/actuator/health",method="GET",'
                 'route="/carts/{customerId}/items"} 100\n'
                 'http_server_requests_seconds_count{uri="/actuator/prometheus",method="GET"} 200\n')
        gin = ('gin_requests_total{code="200",handler="list",host="catalog",method="GET",url="/catalog/products"} 7\n'
               'gin_requests_total{code="500",handler="list",host="pod:8080",method="GET",url="/catalog/products"} 1\n'
               'gin_requests_total{method="POST",url="/catalog/products"} 4\n'
               'gin_requests_total{method="GET",url="/catalog/products/1"} 6\n'
               'gin_requests_total{method="GET",url="/health",path="/catalog/products"} 100\n'
               'gin_requests_total{method="GET",url="/metrics"} 200\n')
        for service, text, target, total in (("catalog", catalog, 9, 18), ("catalog", gin, 8, 18),
                                             ("carts", carts, 3, 12)):
            with (self.subTest(service=service, target=target), patch.object(probes, "service_http", return_value=text),
                  patch.object(metrics, "scrape_pod", return_value=text)):
                self.assertEqual(probes.metrics_count(self.tools, pod, service), (target, text))
                row = metrics.scrape_request_totals(self.cluster, namespace="demo", executor="pod/checkout",
                                                    service=service, pods=[pod])["p"]
                self.assertTrue(row["valid"])
                self.assertEqual(row["requestsTotal"], total)

    def test_probe_distinguishes_idle_route_from_missing_counter(self):
        pod = {"status": {"podIP": "10.0.0.3"}}
        for text in ('gin_requests_total{method="GET",route="/catalog/products"} 0 1230000',
                     'gin_requests_total{method="GET",route="/health"} 10'):
            with self.subTest(text=text), patch.object(probes, "service_http", return_value=text):
                self.assertEqual(probes.metrics_count(self.tools, pod, "catalog"), (0, text))
        for text in ("", "process_cpu_seconds_total 5", "gin_requests_total{"):
            with self.subTest(text=text), patch.object(probes, "service_http", return_value=text):
                with self.assertRaises(metrics.MetricsError):
                    probes.metrics_count(self.tools, pod, "catalog")
