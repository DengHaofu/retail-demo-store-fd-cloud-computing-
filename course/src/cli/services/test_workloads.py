"""离线验证伸缩、停机和数据恢复时的写入顺序、租约检查、卷归属与失败处理。"""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call

from lib.config import params_sha256
from lib.kubernetes import Cluster

from . import OWNER, ServiceError, workloads
from .rollout import Current


class WorkloadTests(unittest.TestCase):
    def setUp(self):
        self.fixed = {"reservationReplicas": 1, "replicas": {"carts": 2}}
        self.settings = SimpleNamespace(
            control_ns="control", controller="b2", targets=["carts"],
            cluster_config={"images": {"helper": "reset-image"}}, params=lambda mode: self.fixed)
        self.catalog = SimpleNamespace(
            namespace="store", business_services=["carts", "ui"],
            workloads=[{"kind": "deployment", "name": "carts"}, {"kind": "deployment", "name": "ui"},
                       {"kind": "statefulset", "name": "db"}],
            restore_volumes=[{"claim": "data", "kind": "statefulset", "workload": "db"}],
            baseline_replicas={"db": 1, "carts": 1, "ui": 1})
        self.pvc = {"metadata": {"name": "data", "uid": "uid", "labels": OWNER.copy()},
                    "status": {"phase": "Bound"}, "spec": {"storageClassName": "standard", "volumeName": "disk"}}
        self.resources = {
            "pvc": {"items": [self.pvc]},
            "pv": {"status": {"phase": "Bound"}, "spec": {"storageClassName": "standard",
                   "claimRef": {"uid": "uid", "name": "data", "namespace": "store"}}},
            "pods": {"items": []}, "jobs": {"items": []}, "hpa": {"items": []},
            "deployment": {"spec": {"replicas": 1}},
        }
        self.cluster = Mock(spec_set=Cluster)
        self.cluster.get.side_effect = lambda resource, *a, **k: self.resources[resource]
        self.cluster.get_optional.side_effect = lambda kind, *a, **k: {"metadata": {}} if kind == "namespace" else None
        self.cluster.workload_pods.return_value = []
        self.cluster.nodes.return_value = [{"metadata": {"name": "worker"},
                                            "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]
        self.check = Mock()
        self.common = dict(cluster=self.cluster, settings=self.settings, catalog=self.catalog,
                           check_write=self.check)
        self.stop = Mock()
        self.reserve = Mock()
        self.mutations = dict(stop_controllers=self.stop, reserve_fixed=self.reserve)
        self.trigger = Mock()
        self.phase = Mock()
        self.record = {"mode": "fixed", "paramsSha256": params_sha256(self.fixed), "manifestSha256": "original"}
        self.probes = workloads.RecoveryProbes(
            dynamodb_table_name=Mock(return_value="cart"), catalog_fingerprint=Mock(return_value="catalog"),
            ensure_dynamodb_table=Mock(), data_counts=Mock(return_value={"orders": 0, "cartItems": 0}))

    def scale(self, service="carts", replicas=2):
        return workloads.scale_service(service, replicas, **self.common, recorded=self.record,
                                       on_trigger=self.trigger)

    def restore(self):
        return workloads.reset_business_data(**self.common, **self.mutations, recorded=self.record,
                                             record_phase=self.phase, probes=self.probes)

    def stop_workloads(self):
        return workloads.stop_workloads(**self.common, **self.mutations, read_state=self.record.copy,
                                        record_phase=self.phase)

    def test_scale_trigger_is_saved_before_scale_and_uid_is_preserved(self):
        seen = []
        self.trigger.side_effect = lambda payload: seen.append(("trigger", payload))
        self.cluster.scale.side_effect = lambda *a, **k: seen.append(("scale", a))
        self.cluster.wait_workload.return_value = {"spec": {"replicas": 2}, "status": {"readyReplicas": 2}}
        self.cluster.workload_pods.side_effect = [[], [{"metadata": {"uid": "p1"}}, {"metadata": {"uid": "p2"}}]]
        result = self.scale()
        self.assertEqual(seen, [("trigger", result["trigger"]), ("scale", ("deployment", "carts", 2))])
        self.assertEqual(result["trigger"]["by"], "cli scale")
        self.assertEqual([result[key] for key in ("from", "to", "desired", "ready", "pods")],
                         [1, 2, 2, 2, ["p1", "p2"]])

    def test_scale_rejects_foreign_service_bad_replicas_and_incomplete_restore(self):
        for service, replicas in [("db", 0), ("carts", -1), ("carts", True)]:
            with self.subTest(service=service, replicas=replicas), self.assertRaises(ServiceError):
                self.scale(service, replicas)
        self.record["phase"] = "restore-failed"
        with self.assertRaisesRegex(ServiceError, "restore-failed"):
            self.scale()
        self.trigger.assert_not_called()
        self.cluster.scale.assert_not_called()

    def test_scale_rejects_hpa_or_active_controller_despite_recorded_fixed(self):
        self.resources["hpa"]["items"] = [{"spec": {"scaleTargetRef": {"name": "carts"}}}]
        with self.assertRaisesRegex(ServiceError, "scale requires fixed mode"):
            self.scale()
        self.resources["hpa"]["items"] = []
        self.cluster.get_optional.side_effect = None
        self.cluster.get_optional.return_value = {"spec": {"replicas": 1}}
        with self.assertRaisesRegex(ServiceError, "scale requires fixed mode"):
            self.scale()
        self.trigger.assert_not_called()
        self.cluster.scale.assert_not_called()

    def test_lease_loss_after_trigger_prevents_scaling(self):
        self.trigger.side_effect = lambda row: setattr(self.check, "side_effect", ServiceError("lease lost"))
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.scale()
        self.cluster.scale.assert_not_called()

    def test_stop_keeps_volumes_and_does_not_create_reset_jobs(self):
        self.record = {"mode": "hpa", "phase": "ready"}
        result = self.stop_workloads()
        self.assertEqual(result["state"], self.record)
        self.phase.assert_called_once_with("stopped", mode="fixed", error=None, lastStopAt=result["checkedAt"])
        self.stop.assert_called_once_with()
        self.reserve.assert_called_once_with()
        self.assertEqual(result["pvc"]["data"]["volume"], "disk")
        self.assertEqual(self.cluster.scale.call_count, 3)
        self.assertTrue(all(item.args[2] == 0 for item in self.cluster.scale.call_args_list))
        self.cluster.delete.assert_not_called()
        self.cluster.apply.assert_not_called()

    def test_stop_stops_writing_as_soon_as_lease_is_lost(self):
        self.cluster.scale.side_effect = lambda *a, **k: setattr(self.check, "side_effect", ServiceError("lease lost"))
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.stop_workloads()
        self.assertEqual(self.cluster.scale.call_count, 1)
        self.reserve.assert_not_called()
        self.phase.assert_not_called()

    def test_stop_preserves_incomplete_restore_and_blocks_deployment(self):
        for phase in ("restoring", "restore-failed"):
            with self.subTest(phase=phase):
                before = {"phase": phase, "error": "not empty", "catalogFingerprint": "abc"}
                self.record = before.copy()
                self.phase.side_effect = lambda phase, **details: self.record.update(phase=phase, **details)
                result = self.stop_workloads()
                self.assertEqual(result["state"], before)
                self.assertEqual(self.record, {**before, "lastStopAt": result["checkedAt"]})
                with self.assertRaisesRegex(ServiceError, "Restore must complete"):
                    Current("fixed", self.record).validate()

    def test_stop_checks_lease_before_recording_after_reservation(self):
        self.reserve.side_effect = lambda: setattr(self.check, "side_effect", ServiceError("lease lost"))
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.stop_workloads()
        self.phase.assert_not_called()

    def test_stop_does_not_report_success_when_state_write_fails(self):
        self.phase.side_effect = ServiceError("write failed")
        with self.assertRaisesRegex(ServiceError, "write failed"):
            self.stop_workloads()
        self.phase.assert_called_once()

    def test_restore_rejects_unregistered_or_unowned_bindings_before_mutation(self):
        valid = deepcopy(self.resources)
        for field, value in (("name", "foreign"), ("labels", {}), ("deletionTimestamp", "now")):
            self.resources = deepcopy(valid)
            self.resources["pvc"]["items"][0]["metadata"][field] = value
            with self.subTest(field=field), self.assertRaises(ServiceError):
                self.restore()
        for field in ("namespace", "uid", "name"):
            self.resources = deepcopy(valid)
            self.resources["pv"]["spec"]["claimRef"][field] = "different"
            with self.subTest(field=field), self.assertRaisesRegex(ServiceError, "PV ownership"):
                self.restore()
        for field, value in (("status", {"phase": "Released"}), ("metadata", {"deletionTimestamp": "now"})):
            self.resources = deepcopy(valid)
            self.resources["pv"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ServiceError, "storage binding"):
                self.restore()
        self.stop.assert_not_called()
        self.phase.assert_not_called()
        self.cluster.scale.assert_not_called()
        self.cluster.apply.assert_not_called()

    def test_restore_rechecks_volume_identity_after_shutdown_before_clearing(self):
        def replace_disk():
            self.pvc["metadata"]["uid"] = "changed"
            self.resources["pv"]["spec"]["claimRef"]["uid"] = "changed"

        self.stop.side_effect = replace_disk
        with self.assertRaisesRegex(ServiceError, "PVC/PV changed"):
            self.restore()
        self.cluster.apply.assert_not_called()
        self.assertEqual([item.args[0] for item in self.phase.call_args_list], ["restoring", "restore-failed"])

    def test_pod_still_present_prevents_reset(self):
        self.resources["pods"]["items"] = [{"status": {"phase": "Running"}}]
        with self.assertRaisesRegex(ServiceError, "remaining Pods"):
            self.restore()
        self.cluster.apply.assert_not_called()
        self.probes.ensure_dynamodb_table.assert_not_called()

    def test_reset_wait_loses_lease_neither_delete_nor_write_failure_state(self):
        def wait(*a, **k):
            self.check.side_effect = ServiceError("lease lost")
            raise TimeoutError("job timed out")

        self.cluster.run.side_effect = wait
        with self.assertRaisesRegex(TimeoutError, "job timed out"):
            self.restore()
        self.cluster.apply.assert_called_once()
        self.cluster.delete.assert_not_called()
        self.assertEqual([item.args[0] for item in self.phase.call_args_list], ["restoring"])
        self.reserve.assert_not_called()

    def test_reset_job_completed_after_lease_loss_cannot_be_deleted(self):
        def wait(*a, **k):
            self.check.side_effect = ServiceError("lease lost")

        self.cluster.run.side_effect = wait
        with self.assertRaisesRegex(ServiceError, "lease lost"):
            self.restore()
        self.cluster.apply.assert_called_once()
        self.cluster.delete.assert_not_called()
        self.assertEqual([item.args[0] for item in self.phase.call_args_list], ["restoring"])
        self.probes.ensure_dynamodb_table.assert_not_called()

    def test_reset_uses_original_binding_restarts_backends_before_services_and_preserves_identity(self):
        result = self.restore()
        self.assertEqual(result["preservedPVCs"], ["data"])
        job, = self.cluster.apply.call_args.args[0]
        volumes = job["spec"]["template"]["spec"]["volumes"]
        self.assertEqual(volumes[0]["persistentVolumeClaim"]["claimName"], "data")
        self.assertEqual(self.cluster.scale.call_args_list[-3:], [
            call("statefulset", "db", 1, namespace="store"),
            call("deployment", "carts", 2, namespace="store"),
            call("deployment", "ui", 1, namespace="store"),
        ])
        self.assertEqual([item.args[0] for item in self.phase.call_args_list], ["restoring", "ready"])
        self.assertEqual(self.phase.call_args.kwargs["manifestSha256"], "original")
        self.reserve.assert_called_once_with()

    def test_restore_never_reuses_identity_of_another_mode(self):
        self.record["mode"] = "hpa"
        self.restore()
        self.assertEqual(self.phase.call_args.kwargs["mode"], "fixed")
        self.assertNotIn("manifestSha256", self.phase.call_args.kwargs)
        self.assertNotIn("paramsSha256", self.phase.call_args.kwargs)

    def test_nonempty_data_after_reset_keeps_failure_phase(self):
        self.probes.data_counts.return_value["orders"] = 1
        with self.assertRaisesRegex(ServiceError, "did not empty"):
            self.restore()
        self.assertEqual(self.phase.call_args.args, ("restore-failed",))
        self.assertIn("did not empty", self.phase.call_args.kwargs["error"])
