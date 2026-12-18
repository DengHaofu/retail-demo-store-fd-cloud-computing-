"""模拟集群，验证命名空间的创建条件，以及租约失效或记录损坏时的写入保护。"""
import unittest
from unittest.mock import Mock, patch

from .. import ServiceError
from . import guard
from .settings import ProjectSettings


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock()
        self.settings = ProjectSettings()

    def test_missing_namespace_cannot_be_created_without_write_check(self):
        self.cluster.get_optional.return_value = None
        with self.assertRaises((ServiceError, TypeError)):
            guard.ensure_namespace(self.cluster, "store")
        self.cluster.create.assert_not_called()

    def test_acquire_only_bootstraps_control_namespace_if_business_disappears(self):
        store = iter([{"metadata": {"labels": guard.OWNER}}])

        def read(kind, name, *args):
            if kind == "namespace" and name == "store":
                return next(store, None)
            return None

        self.cluster.get_optional.side_effect = read
        lock = guard.OperationLock(self.cluster, self.settings, "store", log=Mock())
        with patch.object(guard, "validate_cluster"), patch.object(guard, "Thread"), lock:
            lock.check()
        created = [entry.args[0] for entry in self.cluster.create.call_args_list]
        self.assertEqual([obj["kind"] for obj in created], ["Namespace", "Lease"])
        self.assertEqual(created[0]["metadata"]["name"], self.settings.control_ns)
        self.assertEqual(created[1]["metadata"]["namespace"], self.settings.control_ns)

    def test_failed_lease_check_after_read_blocks_state_and_namespace_writes(self):
        self.cluster.get_optional.return_value = None
        check = Mock(side_effect=[None, ServiceError("lost"), ServiceError("lost")])
        with self.assertRaisesRegex(ServiceError, "lost"):
            guard.write_state(self.cluster, self.settings, check, "ready")
        with self.assertRaisesRegex(ServiceError, "lost"):
            guard.ensure_namespace(self.cluster, "store", check_write=check)
        self.cluster.apply.assert_not_called()
        self.cluster.create.assert_not_called()

    def test_corrupt_phase_cannot_be_overwritten(self):
        for raw in ("not JSON", "[]"):
            self.cluster.get_optional.return_value = {"data": {"state": raw}}
            with self.assertRaisesRegex(ServiceError, "Corrupt"):
                guard.write_state(self.cluster, self.settings, Mock(), "ready")
        self.cluster.apply.assert_not_called()

    def test_expired_lease_does_not_write_on_exit(self):
        lock = guard.OperationLock(self.cluster, self.settings, "store", log=Mock())
        self.cluster.get_optional.return_value = None
        with (patch.object(guard, "validate_cluster"), patch.object(guard, "Thread"),
              patch.object(guard.time, "monotonic", return_value=0) as clock):
            lock.acquire()
            lock.check()
            self.cluster.get_optional.return_value = {"spec": {"holderIdentity": lock.holder}}
            clock.return_value = lock.lease_seconds + 1
            with self.assertRaisesRegex(guard.LeaseLost, "lost"):
                lock.check()
            lock.release()
        self.cluster.replace.assert_not_called()
