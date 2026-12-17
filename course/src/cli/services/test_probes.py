"""商城探针的离线测试，使用替身模拟集群执行、端口转发与 HTTP 响应。"""
import json
import unittest
from contextlib import nullcontext
from io import BytesIO
from unittest.mock import Mock, patch
from urllib.error import HTTPError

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

    def test_lost_lease_stops_checkout_before_the_next_post(self):
        self.tools.check_lease.side_effect = ServiceError("lost lease")
        with self.assertRaisesRegex(ServiceError, "lost lease"):
            probes.service_http(self.tools, "http://carts/items", "POST", {}, executor="pod/checkout")
        self.cluster.exec.assert_not_called()

    def test_metrics_count_returns_only_business_requests_and_keeps_original_text(self):
        pod = {"status": {"podIP": "10.0.0.3"}}
        catalog = ('# HELP gin_requests_total\n'
                   'gin_requests_total{path="/catalog/products"} 13\n'
                   'gin_requests_total{path="/health"} 5\n')
        carts = ('http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="GET"} 3\n'
                 'http_server_requests_seconds_count{uri="/carts/{customerId}/items",method="POST"} 7\n'
                 'http_server_requests_seconds_count{uri="/health",method="GET"} 4\n')
        with patch.object(probes, "service_http", side_effect=[catalog, carts]) as read:
            self.assertEqual(probes.metrics_count(self.tools, pod, "catalog"), (13, catalog))
            self.assertEqual(probes.metrics_count(self.tools, pod, "carts"), (3, carts))
        self.assertEqual([call.args[1] for call in read.call_args_list],
                         ["http://10.0.0.3:8080/metrics", "http://10.0.0.3:8080/actuator/prometheus"])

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
