"""cli.query 的离线测试：事件过滤/去重与服务归属；不访问集群。"""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from lib.kubernetes import KubernetesError
from lib.storage import append_jsonl

from . import views


def _record(ts, service=None, pod=None, category="scaling", source="observe",
            reason="replicasChanged"):
    row = {"record": "events", "category": category, "reason": reason, "ts": ts,
           "source": source}
    if service:
        row["service"] = service
    if pod:
        row["pod"] = pod
    return row


class _FakeContext:
    """query_events 只用到 namespace / control_ns / evidence_rel / namespace_exists。"""

    def __init__(self):
        self.namespace = "retail-dev"
        self.control_ns = "retail-control"

    def evidence_rel(self, path):
        return str(path)

    def namespace_exists(self):
        return False  # 离线测试不走实时集群事件


class EventsCollectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.records_dir = Path(self.tmp.name) / "E01" / "records"
        self.records_dir.mkdir(parents=True)
        now = datetime.now(timezone.utc)
        append_jsonl(self.records_dir / "events.jsonl",
                     _record((now - timedelta(minutes=30)).isoformat(), service="catalog"))
        append_jsonl(self.records_dir / "events.jsonl",
                     _record((now - timedelta(minutes=5)).isoformat(), service="carts"))
        append_jsonl(self.records_dir / "events.jsonl",
                     _record(now.isoformat(), pod="catalog-abc-1", category="podLifecycle",
                             source="kubernetes", reason="Killing"))
        self.ctx = _FakeContext()

    def test_reads_all_records(self):
        result = views.query_events(self.ctx, since=None, service=None,
                                    records_dirs=[self.records_dir])
        self.assertEqual(result["count"], 3)

    def test_no_records_dir_means_no_record_events(self):
        result = views.query_events(self.ctx, since=None, service=None)
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["sources"]["records"], [])

    def test_since_filters_old(self):
        result = views.query_events(self.ctx, since="10m", service=None,
                                    records_dirs=[self.records_dir])
        self.assertEqual(result["count"], 2)

    def test_service_filter_matches_pod_prefix(self):
        result = views.query_events(self.ctx, since=None, service="catalog",
                                    records_dirs=[self.records_dir])
        self.assertEqual(result["count"], 2)
        self.assertTrue(all(e.get("service") == "catalog"
                            or str(e.get("pod", "")).startswith("catalog-")
                            for e in result["events"]))

    def test_dedupe_identical_records(self):
        row = _record("2026-12-08T01:00:00Z", service="catalog")
        append_jsonl(self.records_dir / "events.jsonl", dict(row))
        append_jsonl(self.records_dir / "events.jsonl", dict(row))
        result = views.query_events(self.ctx, since=None, service=None,
                                    records_dirs=[self.records_dir])
        keys = [(e.get("source"), e.get("reason"), e.get("ts")) for e in result["events"]]
        self.assertEqual(len(keys), len(set(keys)))

    def test_manual_trigger_times_and_simultaneous_service_changes(self):
        path = self.records_dir.parent / "other"
        manual = {"record": "events", "source": "scale", "category": "scaling", "service": "carts"}
        earlier = {**manual, "at": "2026-12-08T00:00:00Z", "from": 1, "to": 2}
        later = {**manual, "at": "2026-12-08T00:18:00Z", "from": 2, "to": 1}
        carts = _record("2026-12-08T00:15:00+00:00", service="carts")
        catalog = _record(carts["ts"], service="catalog")
        for row in (later, earlier, carts, catalog, dict(later)):
            append_jsonl(path / "events.jsonl", row)
        result = views.query_events(self.ctx, records_dirs=[path])
        self.assertEqual(result["events"], [earlier, carts, catalog, later])
        now = datetime(2026, 12, 8, 0, 20, tzinfo=timezone.utc)
        with patch.object(views, "utc_now", return_value=now):
            result = views.query_events(self.ctx, records_dirs=[path], since="10m", service="carts")
        self.assertEqual(result["events"], [carts, later])

    def tearDown(self):
        self.tmp.cleanup()


class ClusterViewsTest(unittest.TestCase):
    def setUp(self):
        self.session = Mock(namespace="retail", control_ns="control", targets=["carts"])
        self.session.live_mode.return_value = "fixed"
        self.session.business_deployments.return_value = [
            {"metadata": {"name": "carts"}, "spec": {"selector": {"matchLabels": {"app": "carts"}}}}]
        self.session.cluster.get.return_value = {"items": []}
        self.session.cluster.get_optional.return_value = None
        self.session.cluster.pod_metrics.return_value = {"items": []}

    def test_service_windows_only_use_explicit_dirs_and_skip_invalid_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            one, two = Path(tmp) / "one", Path(tmp) / "two"
            for path, valid, qps in [(one, True, 1), (two, True, 2), (one, False, 3)]:
                append_jsonl(path / "cluster.jsonl", {
                    "record": "cluster", "kind": "service", "service": "carts",
                    "window": {"end": f"2026-12-01T00:00:0{qps}Z", "valid": valid},
                    "qps": {"value": qps},
                })
            self.assertIsNone(views.query_services(self.session)["services"][0]["window"])
            result = views.query_services(self.session, records_dirs=[one])
            self.assertEqual(result["services"][0]["window"]["qps"], 1)
            result = views.query_services(self.session, records_dirs=[two, one])
            self.assertEqual(result["services"][0]["window"]["qps"], 2)

    def test_pod_view_preserves_partial_counter_failures_by_uid(self):
        self.session.cluster.get_optional.return_value = {"kind": "Deployment"}
        self.session.cluster.workload_pods.return_value = [
            {"metadata": {"name": "carts-a", "uid": "a"}},
            {"metadata": {"name": "carts-b", "uid": "b"}},
        ]
        counters = {"a": {"valid": True, "requestsTotal": 6},
                    "b": {"valid": False, "error": "no response"}}
        with patch.object(views.metrics, "scrape_request_totals", return_value=counters):
            first, second = views.query_pods(self.session, "carts")["pods"]
        self.assertEqual(first["requestsTotal"], 6)
        self.assertIsNone(second["requestsTotal"])
        self.assertEqual(second["requestsError"], "no response")
        self.assertFalse(second["requestsValid"])

    def test_partial_event_failure_preserves_other_namespace(self):
        self.session.cluster.get.side_effect = [
            {"items": [{"type": "Warning", "reason": "test"}]},
            KubernetesError("unreachable"),
        ]
        result = views.query_events(self.session)
        self.assertEqual(result["liveErrors"], {"control": "unreachable"})
        self.assertEqual(result["events"][0]["namespace"], "retail")
