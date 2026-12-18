"""验证业务服务识别、Pod 就绪条件和副本控制模式。"""
import unittest
from unittest.mock import Mock

from .resources import business_deployments, pod_ready, read_control_mode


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
