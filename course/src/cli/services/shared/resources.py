"""识别商城业务负载，判断 Pod 是否就绪以及当前由谁控制副本数。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from lib.kubernetes import Cluster


def is_business_deployment(item) -> bool:
    return (item.get("kind", "Deployment") == "Deployment"
            and item.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
            .get("app.kubernetes.io/component") == "service")


def pod_ready(pod) -> bool:
    """检查 Pod 的 Ready 条件是否为 True。"""
    return any(condition.get("type") == "Ready" and condition.get("status") == "True"
               for condition in pod.get("status", {}).get("conditions", []))


def pod_fields(pod: Mapping, usage: Mapping) -> dict:
    """查询和采样共用的 Pod 字段。缺少资源用量时保留空值。"""
    metadata = pod["metadata"]
    status = pod.get("status", {})
    measured = usage.get(metadata["name"])
    return {
        "pod": metadata["name"], "uid": metadata["uid"], "node": pod.get("spec", {}).get("nodeName"),
        "phase": status.get("phase"), "ready": pod_ready(pod),
        "terminating": bool(metadata.get("deletionTimestamp")),
        "restarts": sum(int(c.get("restartCount", 0)) for c in status.get("containerStatuses", [])),
        "cpuMilli": measured["cpuMilli"] if measured else None,
        "memoryMi": measured["memoryMi"] if measured else None,
    }


def endpoint_count(cluster: Cluster, namespace: str, service: str) -> int | None:
    """区分 Endpoints 对象缺失和存在但没有就绪地址。"""
    obj = cluster.get_optional("endpoints", service, namespace)
    if not obj:
        return None
    return sum(len(subset.get("addresses", [])) for subset in obj.get("subsets", []))


def replica_counts(workload: Mapping) -> dict[str, int]:
    """商城 Deployment 和 StatefulSet 的期望、实际及就绪副本数。"""
    status = workload.get("status", {})
    return {"desired": workload["spec"].get("replicas", 1),
            "actual": status.get("replicas", 0), "ready": status.get("readyReplicas", 0)}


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
