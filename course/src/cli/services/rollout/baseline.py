"""评估资源是否足够，安装商城基线，核验副本、持久卷和运行中的镜像。"""
from __future__ import annotations

import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TypedDict

from cli.services import ServiceError, images, require
from cli.services.manifests import Catalog
from lib.kubernetes import effective_requests, quantity

from .modes import Control, live_mode


@dataclass(frozen=True)
class Rollout:
    """汇集部署和核验所需的配置、资源目录和操作回调。命令层管理操作锁和证据目录。"""

    control: Control
    catalog: Catalog
    validate_cluster: Callable[[], list[dict]]
    ensure_namespace: Callable[[str], None]
    ensure_table: Callable[[], object]
    snapshot: Callable[[], dict]
    read_state: Callable[[], dict]
    record_phase: Callable[..., dict]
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
    """核对节点、命名空间归属和资源配额，估算各副本能否分配到工作节点。

    切换模式时允许旧 HPA 暂时保留，其他情况下要求业务命名空间内没有 HPA。
    """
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
    # 先核对资源总量，再模拟逐个副本的调度，避免为超出配额的副本生成庞大的列表。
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


def _initialize_replicas(control: Control, business: Sequence[Mapping]) -> None:
    """渲染后的基线已含 fixed 参数。手动伸缩可影响任何业务服务，只修正仍有差异的副本数。"""
    expected = {obj["metadata"]["name"]: obj["spec"].get("replicas", 1) for obj in business}
    deployments = control.cluster.get("deployment", namespace=control.namespace)["items"]
    actual = {obj["metadata"]["name"]: obj["spec"].get("replicas", 1) for obj in deployments}
    require(expected.keys() <= actual.keys(), "Missing business deployment after applying baseline")
    for name, count in expected.items():
        if actual[name] != count:
            require(live_mode(control) == "fixed", "Cannot initialize replicas with an active controller")
            control.check_lease()
            control.cluster.scale("deployment", name, count, namespace=control.namespace)
    for name, count in expected.items():
        control.cluster.wait_workload("deployment", name, namespace=control.namespace, replicas=count)


def install_baseline(ops: Rollout, items: Sequence[Mapping]) -> dict:
    """先部署后端，等后端就绪后检查并按需创建 DynamoDB 表，最后部署业务服务。"""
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
    _initialize_replicas(control, business)
    result = verify_baseline(ops)
    control.save("verify-baseline", result)
    return result


class RolloutPending(ServiceError):
    """工作负载的实际副本数或就绪状态尚未达到预期。"""


def verify_baseline(ops: Rollout, *, check_lease: bool = True) -> VerificationResult:
    """检查工作负载、PVC 和镜像。自动伸缩期间若副本尚未就绪，可在超时前重试。"""
    control = ops.control
    deadline = time.monotonic() + control.cluster.operation_timeout_seconds
    while True:
        try:
            return _verify_once(ops)
        except RolloutPending:
            if live_mode(control) not in ("autoscaler", "hpa") or time.monotonic() >= deadline:
                raise
            if check_lease:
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
    result: VerificationResult = {
        "passed": True, "namespace": control.namespace, "readyPods": len(active),
        "boundPVCs": len(pvc), "hpaCount": len(hpas),
        "businessServices": catalog.business_services,
        "mode": mode,
        "metricsApiInstalled": bool(control.cluster.apiservice("v1beta1.metrics.k8s.io")),
    }
    return result
