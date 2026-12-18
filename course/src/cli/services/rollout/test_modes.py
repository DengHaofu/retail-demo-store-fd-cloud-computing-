"""离线验证各模式的参数、清单渲染和控制权检查。"""
import unittest
from unittest.mock import Mock

from cli.services import ServiceError as DeploymentError
from cli.services.manifests import hpa_objects, reservation_replicas
from .modes import assert_only_owner, fixed, hpa


class FakeEnvironment:
    namespace = "retail-dev"
    control_ns = "retail-control"
    targets = ["catalog", "carts"]

    def __init__(self, *, controller=None, hpa_params=None, fixed_params=None):
        self.control_plane = {"controller": controller, "controlRequests": {"cpu": "200m", "memory": "256Mi"}}
        self._params = {
            "fixed": fixed_params or {"reservationReplicas": 1, "replicas": {"catalog": 1, "carts": 1}},
            "hpa": hpa_params or {
                "reservationReplicas": 1, "minReplicas": 1, "maxReplicas": 4,
                "cpuUtilization": 60, "scaleUpPeriodSeconds": 15,
                "scaleDownWindowSeconds": 60, "scaleDownPeriodSeconds": 30,
            },
            "autoscaler": {"reservationReplicas": 0},
        }

    def params(self, mode):
        return self._params[mode]


class OwnershipTests(unittest.TestCase):
    def setUp(self):
        self.control = FakeEnvironment()
        self.control.controller = "b2"
        self.cluster = self.control.cluster = Mock()
        self.cluster.get.return_value = {"items": []}
        self.cluster.get_optional.side_effect = [{"metadata": {}}, {"spec": {"replicas": 1}}]
        self.cluster.workload_pods.return_value = [{"metadata": {"uid": "pod-1"}}]

    def test_single_read_for_mode_assertions_and_output(self):
        result = assert_only_owner(self.control, "autoscaler")
        self.assertEqual(result, {"mode": "autoscaler", "hpas": [],
                                  "controllerReplicas": 1, "controllerPods": ["pod-1"]})
        self.cluster.get.assert_called_once_with("hpa", namespace="retail-dev")
        self.assertEqual(self.cluster.get_optional.call_count, 2)
        self.cluster.workload_pods.assert_called_once_with("deployment", "b2", namespace="retail-control")

    def test_missing_namespace_never_counts_as_fixed(self):
        self.cluster.get_optional.side_effect = [None]
        with self.assertRaisesRegex(DeploymentError, "missing"):
            assert_only_owner(self.control, "fixed")
        self.cluster.get.assert_not_called()
        self.cluster.workload_pods.assert_not_called()

    def test_unexpected_hpa_target_rejected_before_reporting_ownership(self):
        self.cluster.get_optional.side_effect = [{"metadata": {}}, None]
        self.cluster.get.return_value = {"items": [
            {"spec": {"scaleTargetRef": {"name": name}}} for name in ("catalog", "unexpected")
        ]}
        with self.assertRaisesRegex(DeploymentError, "CONFLICT"):
            assert_only_owner(self.control, "hpa")


class HpaObjectsTest(unittest.TestCase):
    def test_two_cpu_hpas_with_shared_bounds(self):
        objects = hpa_objects(FakeEnvironment())
        self.assertEqual([item["metadata"]["name"] for item in objects], ["catalog-cpu", "carts-cpu"])
        for item in objects:
            spec = item["spec"]
            self.assertEqual(item["metadata"]["labels"]["course.retail/managed-by"], "environment")
            self.assertEqual((spec["minReplicas"], spec["maxReplicas"]), (1, 4))
            self.assertEqual(spec["metrics"][0]["resource"]["target"]["averageUtilization"], 60)
            self.assertEqual(spec["behavior"]["scaleDown"]["stabilizationWindowSeconds"], 60)

    def test_both_live_and_prepared_hpa_checks_reject_drift(self):
        control = FakeEnvironment()
        control.cluster = Mock()
        items = hpa_objects(control)
        control.cluster.get.return_value = {"items": items}
        for prepared in ((), tuple(hpa_objects(control))):
            control.hpas = prepared
            with self.subTest(prepared=bool(control.hpas)):
                hpa.verify(control)
                items[0]["spec"]["maxReplicas"] += 1
                with self.assertRaisesRegex(DeploymentError, "configuration drift"):
                    hpa.verify(control)
                items[0]["spec"]["maxReplicas"] -= 1

    def test_invalid_bounds_are_rejected(self):
        environment = FakeEnvironment(hpa_params={
            "reservationReplicas": 1, "minReplicas": 4, "maxReplicas": 1,
            "cpuUtilization": 60, "scaleUpPeriodSeconds": 15,
            "scaleDownWindowSeconds": 60, "scaleDownPeriodSeconds": 30,
        })
        with self.assertRaisesRegex(DeploymentError, "minReplicas"):
            hpa_objects(environment)


class FixedParamsTest(unittest.TestCase):
    def test_targets_must_match(self):
        environment = FakeEnvironment(fixed_params={"reservationReplicas": 1, "replicas": {"catalog": 1}})
        with self.assertRaisesRegex(DeploymentError, "registered targets"):
            fixed.check(environment)

    def test_reservation_replicas_must_be_non_negative(self):
        environment = FakeEnvironment(fixed_params={"reservationReplicas": -1, "replicas": {"catalog": 1, "carts": 1}})
        with self.assertRaisesRegex(DeploymentError, "non-negative"):
            reservation_replicas(environment, "fixed")


class HpaStopTests(unittest.TestCase):
    def test_checks_all_target_names_before_first_deletion(self):
        control = Mock(namespace="shop", targets=["catalog"])
        control.cluster.get.return_value = {"items": [
            {"metadata": {"name": name, "labels": {"course.retail/managed-by": "environment"}},
             "spec": {"scaleTargetRef": {"name": name}}} for name in ("catalog", "unknown")]}
        with self.assertRaises(DeploymentError):
            hpa.stop(control)
        control.cluster.delete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
