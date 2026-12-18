"""集群内 API 访问。统一管理请求路径和 ServiceAccount 请求超时。"""
from __future__ import annotations

import functools
from collections.abc import Callable, Mapping

from lib.kubernetes import incluster, quantity

ApiRequest = Callable[..., Mapping[str, object]]


def default_request(timeout_seconds: float) -> ApiRequest:
    return functools.partial(incluster.request, timeout=timeout_seconds)


def cpu_milli(value: object) -> float:
    return float(quantity(str(value)) * 1000)


class KubeView:
    def __init__(self, request: ApiRequest, namespace: str) -> None:
        self.request = request
        self.namespace = namespace

    def _items(self, path: str) -> list[Mapping]:
        items = self.request(path).get("items")
        if not isinstance(items, list):
            raise ValueError(f"expected a list of resources from {path}")
        return items

    def deployment(self, name: str) -> Mapping:
        return self.request(f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{name}")

    def all_pods(self) -> list[Mapping]:
        return self._items("/api/v1/pods")

    def nodes(self) -> list[Mapping]:
        return self._items("/api/v1/nodes")

    def quotas(self) -> list[Mapping]:
        return self._items(f"/api/v1/namespaces/{self.namespace}/resourcequotas")

    def pod_metrics(self) -> list[Mapping]:
        return self._items(f"/apis/metrics.k8s.io/v1beta1/namespaces/{self.namespace}/pods")

    def scale(self, name: str, replicas: int) -> Mapping:
        return self.request(f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{name}/scale",
                            "PATCH", {"spec": {"replicas": replicas}})
