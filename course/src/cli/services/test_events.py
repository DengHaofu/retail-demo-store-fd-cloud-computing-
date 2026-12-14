"""cli.services.events 的离线测试：时段解析、k8s 事件归一、Pod 生命周期迁移与控制器决策解析。"""
import unittest

from cli.services import events


def _k8s_event(reason, kind="Pod", name="catalog-abc-123", uid="u1",
               message="msg", event_type="Normal", ts="2026-12-08T01:00:00Z"):
    return {"reason": reason, "type": event_type, "message": message,
            "lastTimestamp": ts,
            "involvedObject": {"kind": kind, "name": name, "uid": uid},
            "metadata": {"uid": "ev-" + name + reason, "creationTimestamp": ts}}


class ParseSinceTest(unittest.TestCase):
    def test_units(self):
        self.assertEqual(events.parse_since("300s").total_seconds(), 300)
        self.assertEqual(events.parse_since("10m").total_seconds(), 600)
        self.assertEqual(events.parse_since("2h").total_seconds(), 7200)

    def test_rejects_bad_value(self):
        with self.assertRaises(ValueError):
            events.parse_since("10d")


class NormalizeTest(unittest.TestCase):
    def test_pod_lifecycle_with_service_attribution(self):
        record = events.normalize_k8s_event(_k8s_event("Killing"),
                                            services=["catalog", "carts"])
        self.assertEqual(record["category"], "podLifecycle")
        self.assertEqual(record["service"], "catalog")
        self.assertEqual(record["podUid"], "u1")

    def test_pod_lifecycle_without_service_is_dropped(self):
        """控制命名空间等无业务服务归属的 Pod 生命周期是噪音，丢弃。"""
        record = events.normalize_k8s_event(
            _k8s_event("Killing", name="autoscaler-ctrl-1"), services=["catalog"])
        self.assertIsNone(record)

    def test_pulled_not_in_reason_set(self):
        record = events.normalize_k8s_event(_k8s_event("Pulled"), services=["catalog"])
        self.assertIsNone(record)

    def test_hpa_rescale_is_scaling(self):
        record = events.normalize_k8s_event(
            _k8s_event("SuccessfulRescale", kind="HorizontalPodAutoscaler",
                       name="catalog-cpu", uid="h1"),
            services=["catalog"])
        self.assertEqual(record["category"], "scaling")
        self.assertEqual(record["service"], "catalog")

    def test_hpa_rescale_carries_from_to_trigger_result(self):
        record = events.normalize_k8s_event(
            _k8s_event("SuccessfulRescale", kind="HorizontalPodAutoscaler",
                       name="catalog-cpu", uid="h1",
                       message="New size: 3; reason: cpu resource utilization"),
            services=["catalog"])
        self.assertIsNone(record["from"])  # k8s 事件只含新副本数，旧值不可知
        self.assertEqual(record["to"], 3)
        self.assertEqual(record["trigger"], "hpa")
        self.assertEqual(record["result"], "observed")

    def test_warning_is_abnormality(self):
        record = events.normalize_k8s_event(
            _k8s_event("FailedScheduling", event_type="Warning"), services=["catalog"])
        self.assertEqual(record["category"], "abnormality")

    def test_oom_reason_matches_k8s_event_name(self):
        record = events.normalize_k8s_event(
            _k8s_event("OOMKilling", event_type="Warning"), services=["catalog"])
        self.assertEqual(record["category"], "abnormality")

    def test_noise_is_dropped(self):
        record = events.normalize_k8s_event(
            _k8s_event("NodeReady", kind="Node", name="n1", uid="n1"), services=["catalog"])
        self.assertIsNone(record)


class ControllerDecisionsTest(unittest.TestCase):
    def test_parses_json_lines(self):
        seen: set = set()
        text = ('{"ts": "t1", "service": "catalog", "desired": 2}\n'
                'plain log line\n'
                '{"time": "t2", "service": "carts"}\n')
        result = events.controller_decisions(text, seen=seen)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(e["category"] == "decision" for e in result))
        self.assertEqual(result[0]["service"], "catalog")

    def test_dedupes_across_windows(self):
        seen: set = set()
        text = '{"ts": "t1", "service": "catalog"}\n'
        first = events.controller_decisions(text, seen=seen)
        second = events.controller_decisions(text, seen=seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])


class BaselineTest(unittest.TestCase):
    """启动基线：历史事件标记为已见；只记录基线之后出现的事件。"""

    def _item(self, uid, rv="1"):
        return {"metadata": {"uid": uid, "resourceVersion": rv}}

    def test_prefill_excludes_historical_events(self):
        seen: set = set()
        history = [self._item("e1"), self._item("e2")]
        marked = events.prefill_seen(history, namespace="retail-dev", seen=seen)
        self.assertEqual(marked, 2)
        fresh = events.select_new_events(history, namespace="retail-dev", seen=seen)
        self.assertEqual(fresh, [])

    def test_new_events_after_baseline_are_selected(self):
        seen: set = set()
        events.prefill_seen([self._item("e1")], namespace="retail-dev", seen=seen)
        fresh = events.select_new_events(
            [self._item("e1"), self._item("e3")], namespace="retail-dev", seen=seen)
        self.assertEqual([e["metadata"]["uid"] for e in fresh], ["e3"])

    def test_same_event_is_not_selected_twice(self):
        seen: set = set()
        item = self._item("e9")
        first = events.select_new_events([item], namespace="retail-dev", seen=seen)
        second = events.select_new_events([item], namespace="retail-dev", seen=seen)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])

    def test_namespaces_are_deduped_independently(self):
        seen: set = set()
        item = self._item("e1")
        events.prefill_seen([item], namespace="retail-dev", seen=seen)
        fresh = events.select_new_events([item], namespace="retail-control", seen=seen)
        self.assertEqual(len(fresh), 1)


class LifecycleTransitionTest(unittest.TestCase):
    def _pod(self, uid, name, ready, terminating=False):
        pod = {"metadata": {"uid": uid, "name": name, "labels": {}},
               "spec": {"nodeName": "n1"},
               "status": {"phase": "Running",
                          "conditions": [{"type": "Ready",
                                          "status": "True" if ready else "False"}]}}
        if terminating:
            pod["metadata"]["deletionTimestamp"] = "2026-12-08T01:00:00Z"
        return pod

    def test_ready_and_terminated_events(self):
        previous = {"u1": {"pod": "catalog-a", "ready": False, "terminating": False,
                           "service": "catalog"},
                    "u2": {"pod": "carts-b", "ready": True, "terminating": False,
                           "service": "carts"}}
        current = [self._pod("u1", "catalog-a", ready=True)]
        _, records = events.pod_lifecycle_transitions(
            previous, current, ts="2026-12-08T01:00:00Z",
            services=["catalog", "carts"])
        reasons = {(e["podUid"], e["reason"]) for e in records}
        self.assertIn(("u1", "Ready"), reasons)
        self.assertIn(("u2", "Terminated"), reasons)

    def test_new_pod_alone_produces_no_observe_event(self):
        _, records = events.pod_lifecycle_transitions(
            {}, [self._pod("u9", "catalog-c", True)], ts="t",
            services=["catalog"])
        self.assertEqual(records, [])


if __name__ == "__main__":
    unittest.main()
