"""验证业务服务识别、Pod 就绪条件和副本控制模式。"""
import unittest
from unittest.mock import Mock

from .resources import business_deployments, endpoint_count, pod_fields, pod_ready, read_control_mode, replica_counts


def _pod(*conditions):
    return {"metadata": {"name": "p"}, "status": {"conditions": list(conditions)}}


class PodReadyTest(unittest.TestCase):
    def test_ready_true(self):
        self.assertTrue(pod_ready(_pod({"type": "Ready", "status": "True"})))

    def test_ready_false(self):
        self.assertFalse(pod_ready(_pod({"type": "Ready", "status": "False"})))

    def test_no_conditions(self):
        self.assertFalse(pod_ready({"metadata": {"name": "p"}, "status": {}}))
        self.assertFalse(pod_ready({"metadata": {"name": "p"}}))


class ResourceTests(unittest.TestCase):
    def cluster(self, *, exists=True, active=False, pods=False, targets=()):
        cluster = Mock()
        def optional(kind, *args, **kwargs):
            if kind == 'namespace':
                return {'metadata': {}} if exists else None
            return {'spec': {'replicas': int(active)}} if active or pods else None
        cluster.get_optional.side_effect = optional
        cluster.get.return_value = {'items': [
            {'spec': {'scaleTargetRef': {'name': name}}} for name in targets]}
        cluster.workload_pods.return_value = [{}] if pods else []
        return cluster

    def test_pod_fields_preserve_unknown_and_zero_usage(self):
        pod = _pod({"type": "Ready", "status": "True"})
        pod["metadata"].update(uid="u", deletionTimestamp="now")
        pod["status"]["containerStatuses"] = [{"restartCount": 2}, {}, {"restartCount": 3}]
        fields = pod_fields(pod, {})
        self.assertEqual(fields, {"pod": "p", "uid": "u", "node": None, "phase": None,
                                  "ready": True, "terminating": True, "restarts": 5,
                                  "cpuMilli": None, "memoryMi": None})
        measured = pod_fields(pod, {"p": {"cpuMilli": 0, "memoryMi": 0}})
        self.assertEqual((measured["cpuMilli"], measured["memoryMi"]), (0, 0))

    def test_missing_empty_and_ready_endpoints(self):
        cluster = Mock()
        cluster.get_optional.side_effect = [
            None, {"subsets": [{"notReadyAddresses": [{}]}]}, {"subsets": [{"addresses": [{}]}, {"addresses": [{}, {}]}]},
        ]
        for expected in (None, 0, 3):
            self.assertEqual(endpoint_count(cluster, "shop", "catalog"), expected)

    def test_replica_defaults_and_explicit_zero(self):
        self.assertEqual(replica_counts({"spec": {}}), {"desired": 1, "actual": 0, "ready": 0})
        self.assertEqual(replica_counts({"spec": {"replicas": 0}, "status": {"replicas": 2, "readyReplicas": 1}}),
                         {"desired": 0, "actual": 2, "ready": 1})

    def test_control_modes(self):
        for expected, args in (
            ('missing', {'exists': False}), ('fixed', {}),
            ('autoscaler', {'active': True}), ('autoscaler', {'pods': True}),
            ('hpa', {'targets': ('catalog', 'carts')}),
            ('CONFLICT', {'targets': ('catalog',)}),
            ('CONFLICT', {'active': True, 'targets': ('catalog', 'carts')})):
            with self.subTest(expected=expected, args=args):
                self.assertEqual(read_control_mode(self.cluster(**args), 'ns', 'control', 'controller',
                                                   ['catalog', 'carts']), expected)

    def test_business_services_use_template_labels(self):
        cluster = self.cluster()
        service = {'metadata': {'name': 'catalog'}, 'spec': {'template': {'metadata': {
            'labels': {'app.kubernetes.io/component': 'service'}}}}}
        cluster.get.return_value = {'items': [service, {'metadata': {'name': 'redis'}}]}
        self.assertEqual(business_deployments(cluster, 'ns'), [service])
