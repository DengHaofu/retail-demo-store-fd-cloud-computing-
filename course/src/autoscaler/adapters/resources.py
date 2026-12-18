"""将集群资源和 Pod 状态转换为一个周期的资源快照和指标采集目标。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone

from lib.kubernetes import effective_requests, quantity

from ..ports import NodeResources, Observation, PodTarget, QuotaResources, ResourceSnapshot, ServiceResources
from .cluster import KubeView, cpu_milli


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _terminating(pod: Mapping) -> bool:
    return bool(pod.get("metadata", {}).get("deletionTimestamp"))


def _finished(pod: Mapping) -> bool:
    return pod.get("status", {}).get("phase") in ("Succeeded", "Failed")


def _ready(pod: Mapping) -> bool:
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in pod.get("status", {}).get("conditions", []))


def _matches(pod: Mapping, selector: Mapping[str, str]) -> bool:
    labels = pod.get("metadata", {}).get("labels", {}) or {}
    return all(labels.get(key) == value for key, value in selector.items())


def _memory_mi(value: object) -> float:
    return float(quantity(str(value)) / 1024**2)


def _selector(deployment: Mapping) -> dict[str, str]:
    selector = deployment.get("spec", {}).get("selector", {}).get("matchLabels")
    if not selector:
        raise ValueError(f"deployment {deployment.get('metadata', {}).get('name')} has no matchLabels")
    return dict(selector)


def _target(pod: Mapping) -> PodTarget:
    return PodTarget(
        name=pod["metadata"]["name"],
        uid=pod["metadata"]["uid"],
        ip=pod["status"].get("podIP"),
        ready=_ready(pod),
        container_count=len(pod["spec"].get("containers", [])),
    )


def _schedulable(node: Mapping) -> bool:
    if node.get("spec", {}).get("unschedulable"):
        return False
    if "node-role.kubernetes.io/control-plane" in (node.get("metadata", {}).get("labels") or {}):
        return False
    if not any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in node.get("status", {}).get("conditions", [])):
        return False
    return not any(t.get("effect") in ("NoSchedule", "NoExecute") for t in node.get("spec", {}).get("taints", []) or [])


def _node_resources(nodes: Sequence[Mapping], live: Sequence[Mapping],
                    target_uids: set[str]) -> list[NodeResources]:
    node_view: list[NodeResources] = []
    for node in sorted(nodes, key=lambda item: item["metadata"]["name"]):
        if not _schedulable(node):
            continue
        name = node["metadata"]["name"]
        allocatable = node["status"]["allocatable"]
        committed = [0.0, 0.0]
        target = [0.0, 0.0]
        for pod in live:
            if pod["spec"].get("nodeName") != name:
                continue
            requests = effective_requests(pod)
            cpu, memory = float(requests["cpu"] * 1000), float(requests["memory"] / 1024**2)
            committed[0] += cpu
            committed[1] += memory
            if str(pod["metadata"].get("uid")) in target_uids:
                target[0] += cpu
                target[1] += memory
        node_view.append({
            "name": name,
            "freeCpuMilli": cpu_milli(allocatable["cpu"]) - committed[0],
            "freeMemoryMi": _memory_mi(allocatable["memory"]) - committed[1],
            "targetCpuMilli": target[0], "targetMemoryMi": target[1],
        })

    return node_view


def _quota_value(values: Mapping[str, object], kind: str) -> object:
    return values.get(f"requests.{kind}", values.get(kind))


def _quota_resources(quotas: Sequence[Mapping], target_used: Sequence[float]) -> QuotaResources | None:
    # T01 在业务命名空间只配置一项相关配额。
    for item in quotas:
        hard = item.get("spec", {}).get("hard", {})
        used = item.get("status", {}).get("used", {})
        cpu_hard, memory_hard = _quota_value(hard, "cpu"), _quota_value(hard, "memory")
        if cpu_hard is None and memory_hard is None:
            continue
        return {
            "name": item["metadata"]["name"],
            "hardCpuMilli": None if cpu_hard is None else cpu_milli(cpu_hard),
            "hardMemoryMi": None if memory_hard is None else _memory_mi(memory_hard),
            "usedCpuMilli": cpu_milli(_quota_value(used, "cpu") or "0"),
            "usedMemoryMi": _memory_mi(_quota_value(used, "memory") or "0"),
            "targetUsedCpuMilli": target_used[0], "targetUsedMemoryMi": target_used[1],
        }
    return None


class ClusterResourceReader:
    """预算视图：节点余量、配额、目标服务副本状态；失败直接抛出。"""

    def __init__(self, view: KubeView, services: Sequence[str], *, clock: Callable[[], datetime] = utc_now) -> None:
        self.view = view
        self.services = list(services)
        self.clock = clock

    def read(self) -> Observation:
        nodes = self.view.nodes()
        all_pods = self.view.all_pods()
        quotas = self.view.quotas()
        live = [pod for pod in all_pods if not _finished(pod)]

        services: dict[str, ServiceResources] = {}
        targets: dict[str, tuple[PodTarget, ...]] = {}
        target_uids: set[str] = set()
        pending: list[dict[str, object]] = []
        target_used = [0.0, 0.0]
        for name in self.services:
            deployment = self.view.deployment(name)
            selector = _selector(deployment)
            template = effective_requests(deployment["spec"]["template"])
            pods = [pod for pod in live if pod["metadata"].get("namespace") == self.view.namespace
                    and _matches(pod, selector)]
            active = [pod for pod in pods if not _terminating(pod)]
            targets[name] = tuple(_target(pod) for pod in active
                                  if pod.get("status", {}).get("phase") == "Running")
            for pod in pods:
                target_uids.add(str(pod["metadata"]["uid"]))
                requests = effective_requests(pod)
                target_used[0] += float(requests["cpu"] * 1000)
                target_used[1] += float(requests["memory"] / 1024**2)
                if not pod["spec"].get("nodeName") and not _terminating(pod):
                    condition: Mapping = next(
                        (c for c in pod.get("status", {}).get("conditions", [])
                         if c.get("type") == "PodScheduled"), {}
                    )
                    pending.append({"service": name, "pod": pod["metadata"]["name"],
                                    "uid": pod["metadata"]["uid"], "reason": condition.get("reason"),
                                    "message": condition.get("message")})
            services[name] = {
                "desired": int(deployment["spec"].get("replicas", 1)),
                "created": len(active),
                "scheduled": sum(1 for pod in active if pod["spec"].get("nodeName")),
                "ready": sum(1 for pod in active if _ready(pod)),
                "terminating": len(pods) - len(active),
                "podCpuMilli": float(template["cpu"] * 1000),
                "podMemoryMi": float(template["memory"] / 1024**2),
            }

        resources: ResourceSnapshot = {
            "observedAt": self.clock().isoformat(),
            "services": services,
            "nodes": _node_resources(nodes, live, target_uids),
            "quota": _quota_resources(quotas, target_used),
            "pending": pending,
        }
        return Observation(resources=resources, targets=targets)
