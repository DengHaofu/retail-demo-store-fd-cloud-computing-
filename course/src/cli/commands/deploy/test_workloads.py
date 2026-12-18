"""验证伸缩、停机和恢复命令的持锁边界以及停机证据。"""
import unittest
from unittest.mock import MagicMock, Mock, patch

from . import workloads


class MutationTests(unittest.TestCase):
    def test_each_command_acquires_lease_before_calling_the_shared_operation(self):
        for name, op, args in (("scale", "scale_service", {"service": "carts", "replicas": 3}),
                               ("stop", "stop_workloads", {}), ("restore", "restore_data", {})):
            env = MagicMock()
            with (self.subTest(command=name),
                  patch.object(workloads, "command_run", side_effect=lambda cmd, fn: fn(env)) as run,
                  patch.object(workloads, op) as operation):
                def check_lock(*args):
                    env.mutation.return_value.__enter__.assert_called_once()
                    env.mutation.return_value.__exit__.assert_not_called()
                    return {"done": True}

                operation.side_effect = check_lock
                self.assertEqual(getattr(workloads, name)(**args), {"done": True})
                self.assertEqual(run.call_args.args[0], name)
                operation.assert_called_once_with(env, *args.values())
                env.mutation.assert_called_once_with()
                env.mutation.return_value.__exit__.assert_called_once()


class StopStateTests(unittest.TestCase):
    def test_stop_keeps_service_state_when_snapshot_omits_record(self):
        env = Mock()
        recorded = {"phase": "restore-failed", "error": "not empty", "catalogFingerprint": "abc"}
        stopped = {"checkedAt": "now", "state": recorded}
        with (patch.object(workloads.status, "snapshot", return_value={"mode": "missing", "recordedState": {}}),
              patch.object(workloads, "control"),
              patch.object(workloads.workload_service, "stop_workloads", return_value=stopped)):
            result = workloads.stop_workloads(env)
        self.assertEqual(result["state"], recorded)
        self.assertEqual(result["modeBefore"], "missing")
        env.state.assert_not_called()
        env.save.assert_called_once_with("result", result)
