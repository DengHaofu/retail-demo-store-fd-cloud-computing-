"""停机成功不等于数据恢复完成，不能绕过普通部署的恢复保护。"""
import unittest
from unittest.mock import Mock, patch

from cli.services import ServiceError
from cli.services.rollout import Current

from . import stop


class StopStateTests(unittest.TestCase):
    def stop_with_state(self, recorded):
        env = Mock()

        def state(phase=None, **fields):
            if phase:
                recorded.update(phase=phase, **fields)
            return dict(recorded)

        env.state.side_effect = state
        with patch.object(stop.status, "snapshot", return_value={"mode": "missing", "recordedState": {}}), \
             patch.object(stop, "control"), \
             patch.object(stop.workloads, "stop_workloads", return_value={"checkedAt": "now"}):
            return stop.stop_workloads(env)

    def test_stop_preserves_unfinished_restore_even_when_snapshot_omits_record(self):
        for phase in ("restoring", "restore-failed"):
            with self.subTest(phase=phase):
                recorded = {"phase": phase, "error": "not empty", "catalogFingerprint": "abc"}
                self.stop_with_state(recorded)
                self.assertEqual(recorded, {"phase": phase, "error": "not empty",
                                             "catalogFingerprint": "abc", "lastStopAt": "now"})
                with self.assertRaisesRegex(ServiceError, "Restore must complete"):
                    Current("fixed", recorded).validate()

    def test_ordinary_stop_records_fixed_and_returns_previous_state(self):
        recorded = {"phase": "ready", "mode": "hpa"}
        result = self.stop_with_state(recorded)
        self.assertEqual(result["state"], {"phase": "ready", "mode": "hpa"})
        self.assertEqual(recorded, {"phase": "stopped", "mode": "fixed", "error": None, "lastStopAt": "now"})
