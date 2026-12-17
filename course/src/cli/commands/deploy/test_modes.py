"""模式参数与清单渲染的离线测试；不访问集群。"""
import unittest

from cli.commands.deploy import DeploymentError
from cli.commands.deploy.modes import autoscaler, fixed, hpa, reservation_replicas


class FakeDeployContext:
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


class HpaObjectsTest(unittest.TestCase):
    def test_two_cpu_hpas_with_shared_bounds(self):
        objects = hpa.objects(FakeDeployContext())
        self.assertEqual([item["metadata"]["name"] for item in objects], ["catalog-cpu", "carts-cpu"])
        for item in objects:
            spec = item["spec"]
            self.assertEqual(item["metadata"]["labels"]["course.retail/managed-by"], "environment")
            self.assertEqual((spec["minReplicas"], spec["maxReplicas"]), (1, 4))
            self.assertEqual(spec["metrics"][0]["resource"]["target"]["averageUtilization"], 60)
            self.assertEqual(spec["behavior"]["scaleDown"]["stabilizationWindowSeconds"], 60)

    def test_invalid_bounds_are_rejected(self):
        env = FakeDeployContext(hpa_params={
            "reservationReplicas": 1, "minReplicas": 4, "maxReplicas": 1,
            "cpuUtilization": 60, "scaleUpPeriodSeconds": 15,
            "scaleDownWindowSeconds": 60, "scaleDownPeriodSeconds": 30,
        })
        with self.assertRaisesRegex(DeploymentError, "minReplicas"):
            hpa.objects(env)


class FixedParamsTest(unittest.TestCase):
    def test_targets_must_match(self):
        env = FakeDeployContext(fixed_params={"reservationReplicas": 1, "replicas": {"catalog": 1}})
        with self.assertRaisesRegex(DeploymentError, "registered targets"):
            fixed.check(env)

    def test_reservation_replicas_must_be_non_negative(self):
        env = FakeDeployContext(fixed_params={"reservationReplicas": -1, "replicas": {"catalog": 1, "carts": 1}})
        with self.assertRaisesRegex(DeploymentError, "non-negative"):
            reservation_replicas(env, "fixed")


class AutoscalerHandoffTest(unittest.TestCase):
    def test_missing_controller_fails_with_delivery_message(self):
        with self.assertRaisesRegex(DeploymentError, "not been delivered"):
            autoscaler._config(FakeDeployContext(controller=None))


if __name__ == "__main__":
    unittest.main()
