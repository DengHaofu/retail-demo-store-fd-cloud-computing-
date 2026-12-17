"""保护写操作的租约和状态边界，使用替身代替集群。"""
import unittest
from unittest.mock import Mock, patch

from . import ServiceError, guard
from .settings import ProjectSettings


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.cluster = Mock()
        self.settings = ProjectSettings()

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
            with self.assertRaisesRegex(ServiceError, "lost"):
                lock.check()
            lock.release()
        self.cluster.replace.assert_not_called()
