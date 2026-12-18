"""采样服务的离线契约测试。"""
import unittest
from unittest import mock

from .shared import events as event_rules
from . import sampling


def _item(uid, rv="1"):
    return {"metadata": {"uid": uid, "resourceVersion": rv}}


class _FlakyCluster:
    """get_events(namespace)：前 fail_times 次抛异常，之后返回给定事件。"""

    def __init__(self, items, fail_times=0):
        self.items = items
        self.fail_times = fail_times
        self.calls = 0

    def __call__(self, namespace):
        self.calls += 1
        if self.calls <= self.fail_times:
            raise RuntimeError("read timeout")
        return self.items


class BuildBaselineTest(unittest.TestCase):
    def test_first_read_fails_then_recovers(self):
        """首次读取失败、恢复后基线含旧事件；旧事件不落盘、新事件只写一次。"""
        old = _item("old-rescale")
        new = _item("new-killing")
        get_events = _FlakyCluster([old], fail_times=1)
        seen = sampling._build_events_baseline(
            get_events, ("retail-dev", "retail-control"), sleep=lambda s: None)
        self.assertIsNotNone(seen)
        # 恢复后同时存在旧事件和新事件：旧事件已在基线中，不入选
        fresh = event_rules.select_new_events([old, new], namespace="retail-dev",
                                              seen=seen)
        self.assertEqual([e["metadata"]["uid"] for e in fresh], ["new-killing"])
        # 新事件只写一次
        again = event_rules.select_new_events([old, new], namespace="retail-dev",
                                              seen=seen)
        self.assertEqual(again, [])

    def test_exhausted_retries_return_none(self):
        get_events = _FlakyCluster([], fail_times=99)
        seen = sampling._build_events_baseline(get_events, ("retail-dev",),
                                             attempts=3, sleep=lambda s: None)
        self.assertIsNone(seen)
        self.assertEqual(get_events.calls, 3)

    def test_success_marks_both_namespaces(self):
        items = {"retail-dev": [_item("a")], "retail-control": [_item("b"), _item("c")]}
        seen = sampling._build_events_baseline(
            lambda ns: items[ns], ("retail-dev", "retail-control"),
            sleep=lambda s: None)
        self.assertEqual(len(seen), 3)
        self.assertIn(("retail-dev", "a", "1"), seen)
        self.assertIn(("retail-control", "c", "1"), seen)

    def test_failed_namespace_retried_independently(self):
        """一个命名空间失败只重试它自己，不影响已建立基线的另一个。"""
        calls = {"retail-dev": 0, "retail-control": 0}

        def get_events(namespace):
            calls[namespace] += 1
            if namespace == "retail-control" and calls[namespace] == 1:
                raise RuntimeError("timeout")
            return [_item("x")]

        seen = sampling._build_events_baseline(
            get_events, ("retail-dev", "retail-control"), sleep=lambda s: None)
        self.assertIsNotNone(seen)
        self.assertEqual(calls["retail-dev"], 1)
        self.assertEqual(calls["retail-control"], 2)
        self.assertEqual(len(seen), 2)


class _Cluster:
    def nodes(self):
        return [{
            "metadata": {"name": "node-1"},
            "status": {"allocatable": {"cpu": "1", "memory": "1Gi"}},
        }]

    def get(self, resource, **kwargs):  # noqa: ARG002
        return {"items": []}


class _Session:
    namespace = "retail-dev"
    cluster = _Cluster()


class BudgetValidityTest(unittest.TestCase):
    def test_first_window_is_invalid_even_with_usage(self):
        with mock.patch.object(sampling.metrics, "node_usage",
                               return_value={"node-1": {"cpuMilli": 10, "memoryMi": 20}}):
            budget = sampling._budget(_Session(), first_window=True)
        validity = budget["windowValidity"]
        self.assertFalse(validity["valid"])
        self.assertFalse(validity["partial"])
        self.assertEqual(validity["reason"], sampling.FIRST_WINDOW_REASON)

    def test_subsequent_window_with_usage_is_valid(self):
        with mock.patch.object(sampling.metrics, "node_usage",
                               return_value={"node-1": {"cpuMilli": 10, "memoryMi": 20}}):
            budget = sampling._budget(_Session(), first_window=False)
        validity = budget["windowValidity"]
        self.assertTrue(validity["valid"])
        self.assertFalse(validity["partial"])
        self.assertIsNone(validity["reason"])

    def test_usage_error_is_invalid_and_partial(self):
        with mock.patch.object(sampling.metrics, "node_usage",
                               side_effect=RuntimeError("metrics down")):
            budget = sampling._budget(_Session(), first_window=False)
        validity = budget["windowValidity"]
        self.assertFalse(validity["valid"])
        self.assertTrue(validity["partial"])
        self.assertIn("metrics-server", validity["reason"])


class SampleBatchTest(unittest.TestCase):
    def setUp(self):
        self.session = mock.Mock(namespace="retail", control_ns="control", controller="controller",
                                 targets=["carts"], metrics_config={"resolutionSeconds": 15})
        self.session.live_mode.return_value = "fixed"
        self.session.business_deployments.return_value = [{"metadata": {"name": "carts"}}]
        self.deployment = {"spec": {"replicas": 1, "selector": {"matchLabels": {"service": "carts"}}}}
        self.pod = {"metadata": {"name": "carts-1", "uid": "p-1", "labels": {"service": "carts"}},
                    "spec": {"containers": []}, "status": {"phase": "Running"}}
        self.events = [{**_item("old"), "type": "Warning", "reason": "old"}]
        cluster = self.session.cluster
        cluster.nodes.return_value = []
        cluster.get_optional.side_effect = lambda kind, name, ns: self.deployment if name == "carts" else None
        cluster.get.side_effect = self.get
        self.ticks = iter([0, 1, 16, 31])

    def get(self, resource, namespace=None, **kwargs):
        if resource == "pods":
            return {"items": [self.pod]}
        if resource == "events" and namespace == "control":
            return {"items": self.events}
        return {"items": []}

    def test_non_target_pod_keeps_unknown_counter_and_window(self):
        row, = sampling._pod_rows([self.pod], {}, {}, {"pods": {}}, target=False)
        for key in ("requestsValid", "requestsTotal", "windowRequests", "cpuMilli", "memoryMi"):
            self.assertIsNone(row[key])
        self.assertNotIn("requestsError", row)

    def test_baseline_failure_rejects_sampling(self):
        self.session.cluster.get.side_effect = RuntimeError("unavailable")
        with self.assertRaises(sampling.BaselineError):
            sampling.start_sampling(self.session, sleep=lambda _: None)
        self.session.cluster.nodes.assert_not_called()

    def test_cross_window_delta_missing_metrics_events_and_uid_reset(self):
        sampler = sampling.start_sampling(self.session, monotonic=self.ticks.__next__)
        usage = {"carts-1": {"cpuMilli": 10, "memoryMi": 20}}
        counters = [{"p-1": {"valid": True, "requestsTotal": 10}},
                    {"p-1": {"valid": True, "requestsTotal": 40}},
                    {"p-2": {"valid": True, "requestsTotal": 100}}]
        with mock.patch.object(sampling.metrics, "node_usage", return_value={}), \
             mock.patch.object(sampling.metrics, "pod_usage", side_effect=[usage, usage, {}]), \
             mock.patch.object(sampling.metrics, "scrape_request_totals", side_effect=counters):
            first = sampler.sample()
            self.events.append({**_item("new"), "type": "Warning", "reason": "new"})
            self.deployment["spec"]["replicas"] = 2
            second = sampler.sample()
            self.pod["metadata"]["uid"] = "p-2"
            third = sampler.sample()
        self.assertEqual(first.events, [])
        service, budget = first.cluster
        self.assertEqual(service["ts"], budget["ts"])
        self.assertFalse(budget["window"]["valid"])
        self.assertEqual(service["window"]["reason"], sampling.FIRST_WINDOW_REASON)
        self.assertIsNone(service["qps"]["value"])
        self.assertEqual(second.cluster[0]["qps"]["value"], 2)
        self.assertTrue(second.cluster[0]["window"]["valid"])
        self.assertEqual([e["reason"] for e in second.events], ["replicasChanged", "new"])
        self.assertEqual([e["reason"] for e in third.events], ["Terminated"])
        self.assertEqual(third.events[0]["podUid"], "p-1")
        service = third.cluster[0]
        self.assertIsNone(service["qps"]["value"])
        self.assertIsNone(service["cpu"]["usageMilli"])
        self.assertTrue(service["window"]["partial"])
        self.assertIn("usage missing", service["window"]["reason"])
