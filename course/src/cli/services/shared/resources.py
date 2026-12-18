"""识别商城业务负载，判断 Pod 是否就绪以及当前由谁控制副本数。"""
from __future__ import annotations

from collections.abc import Sequence

from lib.kubernetes import Cluster


def is_business_deployment(item) -> bool:
    return (item.get("kind", "Deployment") == "Deployment"
            and item.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
            .get("app.kubernetes.io/component") == "service")


def pod_ready(pod) -> bool:
    """检查 Pod 的 Ready 条件是否为 True。"""
    return any(condition.get("type") == "Ready" and condition.get("status") == "True"
               for condition in pod.get("status", {}).get("conditions", []))


def business_deployments(cluster, namespace: str) -> list[dict]:
    if not cluster.get_optional("namespace", namespace):
        return []
    return [item for item in cluster.get("deployments", namespace=namespace)["items"]
            if is_business_deployment(item)]


def read_control_resources(cluster: Cluster, namespace: str, control_ns: str,
                           controller: str) -> tuple[list, dict | None, list]:
    """读取 HPA、控制器 Deployment 及其 Pod，供模式判断和状态展示共用。"""
    hpas = cluster.get("hpa", namespace=namespace)["items"]
    obj = cluster.get_optional("deployment", controller, control_ns)
    pods = cluster.workload_pods("deployment", controller, namespace=control_ns) if obj else []
    return hpas, obj, pods


def control_mode_from_resources(hpas: list, obj: dict | None, pods: list, targets: Sequence[str]) -> str:
    """根据同一组资源判断副本控制模式，避免重复查询集群。"""
    active = bool(pods) or bool(obj and obj["spec"].get("replicas", 0))
    if active and hpas:
        return "CONFLICT"
    if active:
        return "autoscaler"
    if hpas:
        valid = (len(hpas) == len(set(targets))
                 and {item["spec"]["scaleTargetRef"]["name"] for item in hpas} == set(targets))
        return "hpa" if valid else "CONFLICT"
    return "fixed"


def read_control_mode(cluster: Cluster, namespace: str, control_ns: str, controller: str,
                      targets: Sequence[str]) -> str:
    """根据集群资源判断当前的副本控制模式。

    业务命名空间不存在时返回 missing。HPA 与 B2 同时运行时返回 CONFLICT。
    HPA 的数量或目标与配置不符时也返回 CONFLICT。
    """
    if not cluster.get_optional("namespace", namespace):
        return "missing"
    return control_mode_from_resources(*read_control_resources(cluster, namespace, control_ns, controller), targets)
