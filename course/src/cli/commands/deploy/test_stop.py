"""验证 stop 命令保留服务返回的停机前状态，并将结果写入证据目录。"""
import unittest
from unittest.mock import Mock, patch

from . import stop


class StopStateTests(unittest.TestCase):
    def test_stop_keeps_service_state_when_snapshot_omits_record(self):
        env = Mock()
        recorded = {"phase": "restore-failed", "error": "not empty", "catalogFingerprint": "abc"}
        stopped = {"checkedAt": "now", "state": recorded}
        with (patch.object(stop.status, "snapshot", return_value={"mode": "missing", "recordedState": {}}),
              patch.object(stop, "control"),
              patch.object(stop.workloads, "stop_workloads", return_value=stopped)):
            result = stop.stop_workloads(env)
        self.assertEqual(result["state"], recorded)
        self.assertEqual(result["modeBefore"], "missing")
        env.state.assert_not_called()
        env.save.assert_called_once_with("result", result)
