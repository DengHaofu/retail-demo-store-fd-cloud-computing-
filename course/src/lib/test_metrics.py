"""lib.metrics 的离线测试：Prometheus 文本解析、表达式筛选、业务路由口径与增量。"""
import unittest
from datetime import datetime, timezone

from lib import metrics

CATALOG_TEXT = """# HELP gin_requests_total Number of HTTP requests processed.
# TYPE gin_requests_total counter
gin_requests_total{code="200",host="catalog-abc:8080",method="GET",route="/catalog/products"} 120
gin_requests_total{code="500",host="catalog-abc:8080",method="GET",route="/catalog/products"} 3
gin_requests_total{code="200",host="catalog-abc:8080",method="GET",route="/health"} 900
gin_requests_total{code="200",host="catalog-abc:8080",method="GET",route="/metrics"} 40
# EOF
"""

CARTS_TEXT = """# TYPE http_server_requests_seconds_count counter
http_server_requests_seconds_count{exception="None",method="GET",outcome="SUCCESS",status="200",uri="/carts/{customerId}/items"} 55.0
http_server_requests_seconds_count{exception="None",method="POST",outcome="SUCCESS",status="201",uri="/carts/{customerId}/items"} 12.0
http_server_requests_seconds_count{exception="None",method="GET",outcome="SUCCESS",status="200",uri="/actuator/health/readiness"} 400.0
http_server_requests_seconds_count{exception="None",method="GET",outcome="SUCCESS",status="200",uri="/actuator/prometheus"} 30.0
"""


class ParseTextTest(unittest.TestCase):
    def test_parses_samples_with_labels(self):
        samples = metrics.parse_text(CATALOG_TEXT)
        self.assertEqual(len(samples), 4)
        first = samples[0]
        self.assertEqual(first["metric"], "gin_requests_total")
        self.assertEqual(first["labels"]["route"], "/catalog/products")
        self.assertEqual(first["value"], 120.0)

    def test_rejects_garbage_line(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.parse_text("not a metric line at all!!!")


class SelectTest(unittest.TestCase):
    def test_select_by_name_and_label(self):
        samples = metrics.parse_text(CATALOG_TEXT)
        matched = metrics.select(samples, 'gin_requests_total{route="/health"}')
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["value"], 900.0)

    def test_select_regex_and_negative(self):
        samples = metrics.parse_text(CARTS_TEXT)
        matched = metrics.select(samples, 'http_server_requests_seconds_count{uri=~"/carts.*"}')
        self.assertEqual(len(matched), 2)
        matched = metrics.select(samples, 'http_server_requests_seconds_count{method!="GET"}')
        self.assertEqual(len(matched), 1)

    def test_rejects_bad_expression(self):
        with self.assertRaises(metrics.MetricsError):
            metrics.select([], "sum(rate(x))")


class BusinessRouteTest(unittest.TestCase):
    def test_catalog_excludes_health_and_metrics(self):
        samples = metrics.parse_text(CATALOG_TEXT)
        self.assertEqual(metrics.request_total(samples, "catalog"), 123.0)

    def test_spring_excludes_actuator(self):
        samples = metrics.parse_text(CARTS_TEXT)
        self.assertEqual(metrics.request_total(samples, "carts"), 67.0)

    def test_business_counter_zero_is_valid_but_health_only_is_missing(self):
        for service, counter, labels, health in (
            ("catalog", "gin_requests_total", 'path="/catalog/products"', 'path="/health"'),
            ("catalog", "gin_requests_total", 'url="/catalog/products"', 'url="/health"'),
            ("carts", "http_server_requests_seconds_count", 'uri="/carts/{customerId}/items"', 'uri="/actuator/health"'),
        ):
            with self.subTest(service=service):
                self.assertEqual(metrics.request_counter_name(service), counter)
                samples = metrics.parse_text(f"{counter}{{{health}}} 99\n{counter}{{{labels}}} 0 1230000")
                self.assertEqual(samples[-1]["timestampMs"], 1230000)
                self.assertEqual(metrics.request_total(samples, service), 0)
                with self.assertRaises(metrics.MetricsError):
                    metrics.request_total(samples[:1], service)


class CounterDeltaTest(unittest.TestCase):
    def test_delta_and_total(self):
        before = {"a": {"requestsTotal": 100.0, "valid": True},
                  "b": {"requestsTotal": 50.0, "valid": True}}
        after = {"a": {"requestsTotal": 130.0, "valid": True},
                 "b": {"requestsTotal": 70.0, "valid": True}}
        delta = metrics.counter_delta(before, after)
        self.assertTrue(delta["valid"])
        self.assertEqual(delta["total"], 50.0)
        self.assertEqual(delta["pods"], {"a": 30.0, "b": 20.0})

    def test_first_sample_is_invalid(self):
        after = {"a": {"requestsTotal": 10.0, "valid": True}}
        delta = metrics.counter_delta({}, after)
        self.assertFalse(delta["valid"])
        self.assertIsNone(delta["total"])

    def test_counter_reset_is_invalid(self):
        before = {"a": {"requestsTotal": 100.0, "valid": True}}
        after = {"a": {"requestsTotal": 3.0, "valid": True}}
        delta = metrics.counter_delta(before, after)
        self.assertFalse(delta["valid"])
        self.assertIsNone(delta["total"])

    def test_partial_when_one_pod_fails(self):
        before = {"a": {"requestsTotal": 1.0, "valid": True},
                  "b": {"requestsTotal": 1.0, "valid": True}}
        after = {"a": {"requestsTotal": 5.0, "valid": True},
                 "b": {"requestsTotal": None, "valid": False, "error": "boom"}}
        delta = metrics.counter_delta(before, after)
        self.assertFalse(delta["valid"])
        self.assertTrue(delta["partial"])
        self.assertIsNone(delta["total"])


class QueryTest(unittest.TestCase):
    def test_query_with_injected_fetch(self):
        at = datetime(2026, 12, 8, tzinfo=timezone.utc)
        result = metrics.query(
            endpoint="http://pod:8080/metrics",
            expression='gin_requests_total{route="/catalog/products"}',
            at=at, timeout_seconds=5,
            fetch=lambda url, timeout: CATALOG_TEXT,
        )
        self.assertTrue(result["valid"])
        self.assertEqual(len(result["series"]), 2)
        self.assertEqual(result["at"], at.isoformat())

    def test_query_failure_is_invalid_not_zero(self):
        at = datetime(2026, 12, 8, tzinfo=timezone.utc)

        def boom(url, timeout):
            raise OSError("connection refused")

        result = metrics.query(endpoint="http://pod:8080/metrics",
                               expression="gin_requests_total",
                               at=at, timeout_seconds=5, fetch=boom)
        self.assertFalse(result["valid"])
        self.assertEqual(result["series"], [])
        self.assertIn("connection refused", result["error"])


if __name__ == "__main__":
    unittest.main()
