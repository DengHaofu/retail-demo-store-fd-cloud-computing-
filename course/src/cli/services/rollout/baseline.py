"""商城固定基线的放置校验、安装、就绪与漂移检查。"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict

from cli.services import ServiceError, images, require
from cli.services.manifests import Catalog
from lib.kubernetes import effective_requests, quantity

from .modes import Control, hpa, live_mode


@dataclass(frozen=True)
class Rollout:
    """切换期间的有限操作。锁的生命周期与证据目录由外层管理。"""

    control: Control
    catalog: Catalog
    validate_cluster: Callable[[], list[dict]]
    ensure_namespace: Callable[[str], None]
    ensure_table: Callable[[], object]
    snapshot: Callable[[], dict]
    state: Callable[..., dict]
    locked: list[dict] | None = None


class VerificationResult(TypedDict):
    passed: bool
    namespace: str
    readyPods: int
    boundPVCs: int
    hpaCount: int
    businessServices: list[str]
    mode: str
    metricsApiInstalled: bool


def preflight(ops: Rollout, items: Sequence[Mapping], *, switching: bool = False) -> dict:
    """部署前核对节点、归属、无 HPA、配额与单节点可放置性。"""
    control = ops.control
    nodes = ops.validate_cluster()
    if control.cluster.get_optional("namespace", control.namespace):
        control.check_lease()
        ops.ensure_namespace(control.namespace)
        if not switching:
            require(not control.cluster.get("hpa", namespace=control.namespace)["items"],
                    "Active HPA: stop via the mode owner first")
    remaining = {}
    for node in nodes:
        if "node-role.kubernetes.io/control-plane" in node["metadata"].get("labels", {}):
            continue
        remaining[node["metadata"]["name"]] = [quantity(node["status"]["allocatable"][key]) for key in ("cpu", "memory")]
    for pod in control.cluster.get("pods", all_namespaces=True)["items"]:
        if pod["metadata"]["namespace"] == control.namespace or pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        node_name = pod["spec"].get("nodeName")
        if node_name in remaining:
            requests = effective_requests(pod)
            for index, key in enumerate(("cpu", "memory")):
                remaining[node_name][index] -= requests[key]
    requested = []
    for item in items:
        if item["kind"] in ("Deployment", "StatefulSet"):
            replicas = item["spec"].get("replicas", 1)
            require(type(replicas) is int and replicas >= 0, "Invalid workload replica count")
            request = effective_requests(item["spec"]["template"])
            requested.append((item["metadata"]["name"], replicas, (request["cpu"], request["memory"])))
    # 先按副本数核对总额，通过后再逐个放置，避免为超额副本生成巨大的中间列表。
    total = [sum(count * value[index] for _, count, value in requested) for index in (0, 1)]
    quota = next(item for item in items if item["kind"] == "ResourceQuota")["spec"]["hard"]
    require(total[0] <= quantity(quota["requests.cpu"]) <= sum(value[0] for value in remaining.values()),
            "Shared CPU budget cannot fit")
    require(total[1] <= quantity(quota["requests.memory"]) <= sum(value[1] for value in remaining.values()),
            "Shared memory budget cannot fit")
    placement = {}
    for name, count, request in sorted(requested, key=lambda row: row[2][1], reverse=True):
        for replica in range(count):
            fits = [node for node, free in remaining.items() if all(free[index] >= request[index] for index in (0, 1))]
            require(fits, f"No worker can fit {name}")
            node = max(fits, key=lambda candidate: remaining[candidate][1])
            placement[name if count == 1 else f"{name}[{replica}]"] = node
            remaining[node] = [remaining[node][index] - request[index] for index in (0, 1)]
    result = {
        "passed": True,
        "baselineCpuMilli": int(total[0] * 1000),
        "baselineMemoryMi": int(total[1] / 1024**2),
        "quota": quota,
        "illustrativePlacement": placement,
        "note": "Placement is a feasibility check, not a scheduler reservation; "
                "existing PVC node affinity is checked by actual rollout.",
    }
    control.save("preflight", result)
    return result


def install_baseline(ops: Rollout, items: Sequence[Mapping]) -> dict:
    """先后端后业务地应用清单；DynamoDB 表只在缺失时创建。"""
    control = ops.control
    business = [item for item in items if item["kind"] == "Deployment"
                and item["metadata"]["name"] in ops.catalog.business_services]
    infrastructure = [item for item in items if item not in business]
    control.tools.log("Applying backends before business services")
    control.cluster.apply(infrastructure, dry_run=True)
    control.check_lease()
    control.cluster.apply(infrastructure, dry_run=False)
    for volume in ops.catalog.restore_volumes:
        control.cluster.wait_workload(volume["kind"], volume["workload"], namespace=control.namespace)
    control.check_lease()
    ops.ensure_table()
    control.cluster.apply(business, dry_run=True)
    control.check_lease()
    control.cluster.apply(business, dry_run=False)
    for name in ops.catalog.business_services:
        control.cluster.wait_workload("deployment", name, namespace=control.namespace)
    return verify_deployment(ops)


class RolloutPending(ServiceError):
    """A snapshot taken while the controller is changing replica counts."""


def verify_deployment(ops: Rollout) -> VerificationResult:
    """只读核验工作负载和镜像。自动模式允许短暂收敛，超时或漂移即失败。"""
    control = ops.control
    deadline = time.monotonic() + control.cluster.operation_timeout_seconds
    while True:
        try:
            return _verify_once(ops)
        except RolloutPending:
            if live_mode(control) not in ("autoscaler", "hpa") or time.monotonic() >= deadline:
                raise
            control.check_lease()
            time.sleep(2)


def _verify_once(ops: Rollout) -> VerificationResult:
    control = ops.control
    catalog = ops.catalog
    pods = control.cluster.get("pods", namespace=control.namespace)["items"]
    pvc = control.cluster.get("pvc", namespace=control.namespace)["items"]
    deployments = control.cluster.get("deployment", namespace=control.namespace)["items"]
    stateful = control.cluster.get("statefulset", namespace=control.namespace)["items"]
    hpas = control.cluster.get("hpa", namespace=control.namespace)["items"]
    control.save("pods", pods)
    control.save("pvc", pvc)
    control.save("workloads", deployments + stateful)
    require(len(deployments) == catalog.deployment_count
            and len(stateful) == catalog.statefulset_count, "Unexpected workload set")
    live_names = {item["metadata"]["name"] for item in deployments + stateful}
    require(live_names == catalog.workload_names, "Live workload set differs from rendered manifest")
    require(len(pvc) == len(catalog.restore_volumes)
            and all(claim["status"]["phase"] == "Bound" for claim in pvc), "PVCs are not bound")
    active = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")
              and pod["status"]["phase"] not in ("Succeeded", "Failed")]
    ready = [pod for pod in active if any(condition["type"] == "Ready" and condition["status"] == "True"
                                          for condition in pod["status"].get("conditions", []))]
    locked = ops.locked if ops.locked is not None else images.locked_images(control.tools)["images"]
    images.verify_running_images(control.tools, locked, deployments + stateful, ready)
    mode = live_mode(control)
    require(mode in ("fixed", "hpa", "autoscaler"), "Platform has incomplete or conflicting controller state")
    desired_total = 0
    fixed = control.params("fixed")["replicas"]
    hpa_params = control.params("hpa")
    pending = []
    for workload in deployments + stateful:
        name = workload["metadata"]["name"]
        desired = workload["spec"].get("replicas", 1)
        desired_total += desired
        if name in control.targets:
            require(name in fixed, "fixed: missing target replica count: " + name)
            if mode == "fixed":
                require(desired == int(fixed[name]), "Fixed replica allocation changed: " + name)
            else:
                require(hpa_params["minReplicas"] <= desired <= hpa_params["maxReplicas"],
                        "Target replicas outside shared bounds")
        else:
            require(desired == int(catalog.baseline_replicas[name]),
                    "Baseline replica allocation changed: " + name)
        status_obj = workload.get("status", {})
        if (status_obj.get("observedGeneration", 0) < workload["metadata"]["generation"]
                or status_obj.get("replicas", 0) != desired
                or status_obj.get("readyReplicas", 0) != desired):
            pending.append(name)
    if pending or len(ready) != len(active) or len(active) != desired_total:
        raise RolloutPending(f"Workloads have not converged: {pending}, "
                             f"ready={len(ready)}, active={len(active)}, desired={desired_total}")
    if mode == "hpa":
        expected_hpas = {item["metadata"]["name"]: item["spec"] for item in (control.hpas or hpa.objects(control))}
        for item in hpas:
            require(item["metadata"].get("labels", {}).get("course.retail/managed-by") == "environment",
                    "Unowned HPA")
            expected = expected_hpas.get(item["metadata"]["name"])
            require(expected is not None and all(item["spec"].get(key) == expected[key]
                                                 for key in ("scaleTargetRef", "minReplicas", "maxReplicas", "metrics", "behavior")),
                    "HPA configuration drift")
    result: VerificationResult = {
        "passed": True, "namespace": control.namespace, "readyPods": len(active),
        "boundPVCs": len(pvc), "hpaCount": len(hpas),
        "businessServices": catalog.business_services,
        "mode": mode,
        "metricsApiInstalled": bool(control.cluster.apiservice("v1beta1.metrics.k8s.io")),
    }
    control.save("verify-result", result)
    return result
