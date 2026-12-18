"""商城探针的离线测试，使用替身模拟集群执行、端口转发与 HTTP 响应。"""
import json
import shutil
import subprocess
import unittest
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from lib import metrics

from . import ServiceError, probes


def _missing_table():
    return HTTPError("http://db", 400, "Bad Request", {}, BytesIO(b"ResourceNotFoundException"))


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock()
        self.cluster.get.return_value = {"data": {
            "RETAIL_CART_PERSISTENCE_DYNAMODB_CREATE_TABLE": "false",
            "RETAIL_CART_PERSISTENCE_DYNAMODB_TABLE_NAME": "cart-test",
        }}
        self.tools = probes.ProbeTools(
            cluster=self.cluster, namespace="demo", forward=Mock(return_value=nullcontext("http://ui")),
            save=Mock(), write_text=Mock(), check_lease=Mock(),
        )

    def test_service_http_uses_a_ready_non_terminating_pod_and_checks_status(self):
        ready = {"conditions": [{"type": "Ready", "status": "True"}]}
        self.cluster.workload_pods.return_value = [
            {"metadata": {"name": "dying", "deletionTimestamp": "now"}, "status": ready},
            {"metadata": {"name": "starting"}, "status": {}},
            {"metadata": {"name": "live"}, "status": ready},
        ]
        self.cluster.exec.side_effect = [
            json.dumps({"status": 200, "body": '[{"id": "p"}]'}),
            json.dumps({"status": 503, "body": "unavailable"}),
        ]
        self.assertEqual(probes.service_http(self.tools, "http://catalog/"), [{"id": "p"}])
        self.assertEqual(self.cluster.exec.call_args.args[:2], ("demo", "pod/live"))
        with self.assertRaisesRegex(ServiceError, "HTTP 503"):
            probes.service_http(self.tools, "http://catalog/")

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

    def test_lost_lease_stops_checkout_before_the_next_post(self):
        self.tools.check_lease.side_effect = ServiceError("lost lease")
        with self.assertRaisesRegex(ServiceError, "lost lease"):
            probes.service_http(self.tools, "http://carts/items", "POST", {}, executor="pod/checkout")
        self.cluster.exec.assert_not_called()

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

    def test_create_missing_table_requires_lease_and_waits_for_active(self):
        table = {"KeySchema": [{"AttributeName": "id", "KeyType": "HASH"}],
                 "GlobalSecondaryIndexes": [{"IndexName": "idx_global_customerId"}]}
        self.cluster.wait_for.side_effect = lambda name, check, timeout: self.assertTrue(check())
        with patch.object(probes, "dynamodb", side_effect=[
            _missing_table(), {"TableDescription": table}, {"Table": {"TableStatus": "ACTIVE"}},
        ]) as db:
            report = probes.ensure_dynamodb_table(self.tools)
        self.tools.check_lease.assert_called_once()
        self.assertEqual([call.args[1] for call in db.call_args_list],
                         ["DescribeTable", "CreateTable", "DescribeTable"])
        self.assertEqual(report["name"], "cart-test")
        self.tools.save.assert_called_once_with("dynamodb-table", report)

    def test_lost_lease_prevents_table_creation(self):
        self.tools.check_lease.side_effect = ServiceError("lease lost")
        with patch.object(probes, "dynamodb", side_effect=_missing_table()) as db:
            with self.assertRaisesRegex(ServiceError, "lease lost"):
                probes.ensure_dynamodb_table(self.tools)
        db.assert_called_once_with(self.tools, "DescribeTable", {"TableName": "cart-test"})
        self.tools.save.assert_not_called()

    def test_counts_follow_all_cart_pages_and_use_order_ids_and_redis_size(self):
        key = {"id": {"S": "next"}}
        self.cluster.exec.side_effect = ["7\n", '["a","b"]\n']
        with patch.object(probes, "dynamodb", side_effect=[
            {"Count": 2, "LastEvaluatedKey": key}, {"Count": 3},
        ]) as db:
            self.assertEqual(probes.data_counts(self.tools), {"orders": 2, "cartItems": 5, "checkoutKeys": 7})
        self.assertEqual(db.call_args.args[2]["ExclusiveStartKey"], key)
        self.tools.check_lease.assert_not_called()

    def test_smoke_verifies_confirmation_against_postgres_and_saves_evidence(self):
        shipping = '<input name="delivery-1" value="token1">'
        for order, passed in (("new", True), ("other", False)):
            with self.subTest(order=order), patch.object(probes, "build_opener") as build:
                responses = ["home", '[{"id":"p","name":"Coffee"}]', "detail", "added", "Coffee",
                             "checkout", shipping, "delivery", "Coffee new"]
                self.cluster.exec.side_effect = ['["old"]', json.dumps(["old", order])]
                build.return_value.open.side_effect = [
                    nullcontext(Mock(status=200, read=Mock(return_value=body.encode()))) for body in responses
                ]
                if passed:
                    result = probes.smoke(self.tools)
                    self.assertEqual(result["createdOrderId"], "new")
                    self.assertEqual(result["postgresOrderCountAfter"], 2)
                    self.assertEqual(len(result["steps"]), len(responses))
                    self.tools.write_text.assert_called_once_with("checkout-delivery.html", shipping)
                    self.tools.save.assert_called_with("http-steps", result["steps"])
                else:
                    with self.assertRaisesRegex(ServiceError, "new PostgreSQL order"):
                        probes.smoke(self.tools)
