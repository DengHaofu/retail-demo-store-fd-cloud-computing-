"""平台只读状态与预算。现场控制权、实际用量和部署记录彼此独立。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, TypedDict

from lib.config import ConfigError
from lib.kubernetes import Cluster, effective_requests, quantity, read_resources

from . import require
from .settings import ProjectSettings

if TYPE_CHECKING:
    from .manifests import Catalog


INCOMPLETE_RESTORE_PHASES = ("restoring", "restore-failed")


def is_business_deployment(item) -> bool:
    return (item.get("kind", "Deployment") == "Deployment"
            and item.get("spec", {}).get("template", {}).get("metadata", {}).get("labels", {})
            .get("app.kubernetes.io/component") == "service")


def pod_ready(pod) -> bool:
    """Pod 就绪：任一 Ready 条件为 True。"""
    return any(condition.get("type") == "Ready" and condition.get("status") == "True"
               for condition in pod.get("status", {}).get("conditions", []))


def business_deployments(cluster, namespace: str) -> list[dict]:
    if not cluster.get_optional("namespace", namespace):
        return []
    return [item for item in cluster.get("deployments", namespace=namespace)["items"]
            if is_business_deployment(item)]


def _control_resources(cluster: Cluster, namespace: str, control_ns: str,
                       controller: str) -> tuple[list, dict | None, list]:
    hpas = cluster.get("hpa", namespace=namespace)["items"]
    obj = cluster.get_optional("deployment", controller, control_ns)
    pods = cluster.workload_pods("deployment", controller, namespace=control_ns) if obj else []
    return hpas, obj, pods


def _control_mode(hpas: list, obj: dict | None, pods: list, targets: Sequence[str]) -> str:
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
    """只读现场资源。命名空间不存在返回 missing，同时存在多个控制方返回 CONFLICT。"""
    if not cluster.get_optional("namespace", namespace):
        return "missing"
    return _control_mode(*_control_resources(cluster, namespace, control_ns, controller), targets)


def status_mode(actual: str, recorded: Mapping) -> str:
    """保留旧 CLI 诊断值。恢复阶段只覆盖无自动控制方的 fixed，不覆盖实时冲突。"""
    phase = recorded.get("phase")
    if actual == "fixed" and phase in (*INCOMPLETE_RESTORE_PHASES, "switch-failed"):
        return str(phase)
    return actual


def control_usage(cluster: Cluster, control_ns: str) -> dict:
    """记录控制组件实际用量；缺失不是零用量。"""
    samples, errors = [], []
    for namespace in (control_ns, "kube-system"):
        try:
            data = cluster.pod_metrics(namespace).get("items", [])
        except Exception as error:
            errors.append({"namespace": namespace, "error": str(error)})
            continue
        for pod in data:
            name = pod["metadata"]["name"]
            if namespace == "kube-system" and not name.startswith(("metrics-server-", "kube-controller-manager-")):
                continue
            samples.append({
                "namespace": namespace, "pod": name,
                "timestamp": pod["timestamp"], "window": pod["window"],
                "cpuMilli": str(sum(quantity(container["usage"]["cpu"]) * 1000 for container in pod["containers"])),
                "memoryMi": str(sum(quantity(container["usage"]["memory"]) / 1024**2 for container in pod["containers"])),
            })
    return {"samples": samples, "unavailable": errors,
            "note": "kube-controller-manager is shared; its CPU cannot be attributed solely to HPA. "
                    "Missing samples are not zero usage."}


def controller_snapshot(cluster: Cluster, control_ns: str, controller: dict | None, pods: list) -> dict:
    """只读控制器健康和最近执行结果，无法访问时保留 Pod 身份和诊断信息。"""
    spec = controller["spec"] if controller else {}
    observed = controller.get("status", {}) if controller else {}
    state = {"desired": spec.get("replicas", 0), "actual": observed.get("replicas", 0),
             "ready": observed.get("readyReplicas", 0), "pods": [p["metadata"]["uid"] for p in pods],
             "healthy": None, "configSha256": None, "lastSuccessAt": None, "lastExecution": None}
    if not pods and not state["desired"]:
        return state
    state["healthy"] = False
    if len(pods) != 1:
        return {**state, "error": "Expected one controller Pod"}
    pod = pods[0]
    try:
        container = pod["spec"]["containers"][0]
        state.update(image=container["image"], imageID=pod["status"]["containerStatuses"][0]["imageID"])
        port = container["ports"][0]["containerPort"]
        path = f"/api/v1/namespaces/{control_ns}/pods/{pod['metadata']['name']}:{port}/proxy/"
        info = cluster.get_raw(path + "status")
        cycle = info.get("lastCycle") or {}
        execution = cycle.get("execution") or {}
        state.update(configSha256=info["configSha256"], lastSuccessAt=info["lastSuccessAt"],
                     lastCycle=cycle, lastExecution=execution)
        state["healthy"] = (cluster.get_raw(path + "healthz")["ok"]
                            and cluster.get_raw(path + "readyz")["ok"]
                            and cycle.get("ok") is True
                            and not any(result.get("status") == "failed" for result in execution.values()))
    except Exception as error:
        state["error"] = str(error)
    return state


class PlatformSnapshot(TypedDict):
    mode: str
    hpas: list[dict]
    controller: dict | None
    replicas: dict[str, dict]
    controlUsage: dict
    metricsApiInstalled: bool


def read_status(cluster: Cluster, settings: ProjectSettings, namespace: str) -> PlatformSnapshot:
    """只读平台现场，不读取部署记录。资源查询失败向上报告，指标缺失保留原因。"""
    control_ns = settings.control_ns
    usage = control_usage(cluster, control_ns)
    metrics_api = bool(cluster.apiservice("v1beta1.metrics.k8s.io"))
    if not cluster.get_optional("namespace", namespace):
        return {"mode": "missing", "hpas": [], "controller": None, "replicas": {},
                "controlUsage": usage, "metricsApiInstalled": metrics_api}
    workloads = cluster.get("deployments", namespace=namespace)["items"]
    stateful = cluster.get("statefulsets", namespace=namespace)["items"]
    # 从同一组现场对象同时派生模式与明细，避免再次读取时恰好遇到控制权切换。
    hpas, obj, pods = _control_resources(cluster, namespace, control_ns, settings.controller)
    controller = controller_snapshot(cluster, control_ns, obj, pods)
    controller["usage"] = [row for row in usage["samples"]
                           if row["namespace"] == control_ns and row["pod"].startswith(settings.controller + "-")]
    replicas = {}
    for workload in workloads + stateful:
        replicas[workload["metadata"]["name"]] = {
            "desired": workload["spec"].get("replicas", 1),
            "actual": workload.get("status", {}).get("replicas", 0),
            "ready": workload.get("status", {}).get("readyReplicas", 0),
        }
    return {
        "mode": _control_mode(hpas, obj, pods, settings.targets),
        "hpas": [{
            "name": item["metadata"]["name"],
            "target": item["spec"]["scaleTargetRef"]["name"],
            "desired": item.get("status", {}).get("desiredReplicas"),
            "current": item.get("status", {}).get("currentReplicas"),
            "conditions": item.get("status", {}).get("conditions", []),
        } for item in hpas],
        "controller": controller,
        "replicas": replicas,
        "controlUsage": usage,
        "metricsApiInstalled": metrics_api,
    }


def reported_parameters(read_params: Callable[[str], Mapping]) -> dict:
    """读取预算参数。B2 配置损坏仅记录诊断，不影响 fixed 和 hpa。"""
    params = {mode: read_params(mode) for mode in ("fixed", "hpa")}
    try:
        params["autoscaler"] = read_params("autoscaler")
    except ConfigError as error:
        params["autoscaler"] = {"unavailable": str(error)}
    return params


class BudgetSnapshot(TypedDict):
    passed: bool
    observedAt: str
    businessQuota: dict
    controlReserved: dict
    nodeResources: list
    categories: dict[str, list]
    parameters: dict
    controlUsage: dict
    note: str


def read_budget(cluster: Cluster, settings: ProjectSettings, catalog: Catalog, *,
                read_inventory: Callable = read_resources,
                on_resources: Callable[[Mapping], object] | None = None) -> BudgetSnapshot:
    """读取预算及实际用量。可将原始账目交给证据回调，预算不足时抛出 ServiceError。"""
    namespace, control_ns = catalog.namespace, settings.control_ns
    data = read_inventory(kubeconfig=settings.kubeconfig_path, context=settings.context,
                          namespace=namespace, deployments=catalog.business_services, timeout_seconds=30)
    if on_resources is not None:
        on_resources(data)
    quota_name = str(catalog.quota["metadata"]["name"])
    quota = cluster.get("resourcequota", quota_name, namespace=namespace)["spec"]["hard"]
    reserved = settings.control_plane["controlRequests"]
    categories = {key: [] for key in ("system", "backends", "fixedBusiness", "targets", "control")}
    workers = {node["metadata"]["name"]: node["status"]["allocatable"] for node in data["nodes"]
               if "node-role.kubernetes.io/control-plane" not in node["metadata"].get("labels", {})}
    available = {key: sum(quantity(alloc[key]) for alloc in workers.values()) for key in ("cpu", "memory")}
    other = {key: Decimal(0) for key in available}
    for pod in data["pods"]:
        if pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        pod_ns = pod["metadata"]["namespace"]
        labels = pod["metadata"].get("labels", {})
        name = labels.get("app.kubernetes.io/name")
        if pod_ns == control_ns:
            category = "control"
        elif pod_ns != namespace:
            category = "system"
        elif labels.get("app.kubernetes.io/component") != "service":
            category = "backends"
        elif name in settings.targets:
            category = "targets"
        else:
            category = "fixedBusiness"
        request = effective_requests(pod)
        # 配额和控制预留各算一次，仅扣除已调度到工作节点上的其他请求。
        if category == "system" and pod["spec"].get("nodeName") in workers:
            for key in other:
                other[key] += request[key]
        categories[category].append({
            "name": pod["metadata"]["name"], "uid": pod["metadata"]["uid"],
            "node": pod["spec"].get("nodeName"),
            "cpuMilli": str(request["cpu"] * 1000), "memoryMi": str(request["memory"] / 1024**2),
        })
    for key in available:
        require(quantity(quota["requests." + key]) + quantity(reserved[key]) + other[key] <= available[key],
                f"Shared {key} budget cannot fit")
    return {
        "passed": True, "observedAt": datetime.now(timezone.utc).isoformat(),
        "businessQuota": quota, "controlReserved": reserved,
        "nodeResources": data["nodeResources"], "categories": categories,
        "parameters": reported_parameters(settings.params),
        "controlUsage": control_usage(cluster, control_ns),
        "note": "Control reservation is counted once; requests budget is not actual usage. Formal parameters await S0.",
    }
