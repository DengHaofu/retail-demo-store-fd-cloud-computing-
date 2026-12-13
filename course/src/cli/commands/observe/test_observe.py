"""cli.observe 的离线测试：事件启动基线的重试与失败语义；不访问集群。"""
import unittest

from cli.commands.observe import sampler
from cli.services import events as event_rules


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
        seen = sampler.build_events_baseline(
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
        seen = sampler.build_events_baseline(get_events, ("retail-dev",),
                                             attempts=3, sleep=lambda s: None)
        self.assertIsNone(seen)
        self.assertEqual(get_events.calls, 3)

    def test_success_marks_both_namespaces(self):
        items = {"retail-dev": [_item("a")], "retail-control": [_item("b"), _item("c")]}
        seen = sampler.build_events_baseline(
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

        seen = sampler.build_events_baseline(
            get_events, ("retail-dev", "retail-control"), sleep=lambda s: None)
        self.assertIsNotNone(seen)
        self.assertEqual(calls["retail-dev"], 1)
        self.assertEqual(calls["retail-control"], 2)
        self.assertEqual(len(seen), 2)


if __name__ == "__main__":
    unittest.main()
