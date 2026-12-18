"""查询集群状态和资源预算，结合操作记录生成诊断信息。"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, NotRequired, TypedDict

from lib.config import ConfigError
from lib.kubernetes import Cluster, KubernetesError, effective_requests, quantity

from .shared.resources import control_mode_from_resources, pod_ready, read_control_resources, replica_counts
from .shared.settings import ProjectSettings

if TYPE_CHECKING:
    from .manifests import Catalog


INCOMPLETE_RESTORE_PHASES = ("restoring", "restore-failed")


def status_mode(actual: str, recorded: Mapping) -> str:
    """若当前模式为 fixed，优先显示未完成的恢复阶段或切换失败状态。其他模式保持原样。"""
    phase = recorded.get("phase")
    if actual == "fixed" and phase in (*INCOMPLETE_RESTORE_PHASES, "switch-failed"):
        return str(phase)
    return actual


def deployment_identity(mode: str | None, recorded: Mapping) -> dict:
    """从部署记录中提取身份字段。指定模式与记录不符时返回空字典。"""
    if mode is not None and mode != recorded.get("mode"):
        return {}
    fields = ("version", "digest", "paramsSha256", "manifestSha256",
              "controllerImageDigest", "controllerConfigSha256")
    return {name: recorded[name] for name in fields if name in recorded}


def diagnostic_snapshot(cluster: Cluster, settings: ProjectSettings, namespace: str,
                        read_state: Callable[[], dict]) -> dict:
    """合并集群状态和操作记录。业务命名空间不存在时跳过记录查询，保留 missing 状态。"""
    current = read_status(cluster, settings, namespace)
    recorded = {} if current["mode"] == "missing" else read_state()
    return {**current, "mode": status_mode(current["mode"], recorded), "recordedState": recorded}


def control_usage(cluster: Cluster, control_ns: str) -> dict:
    """采集控制组件的实际用量。查询失败时记录原因，避免将缺失的指标计为零。"""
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
    """读取控制器的健康状态和最近一次执行结果。无法访问控制器时保留 Pod UID 和错误信息。"""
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
                            and pod_ready(pod) and not pod["metadata"].get("deletionTimestamp")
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
    metricsApiInstalled: bool | None
    metricsApiError: NotRequired[str]


def read_status(cluster: Cluster, settings: ProjectSettings, namespace: str) -> PlatformSnapshot:
    """查询集群当前状态，不读取部署记录。资源查询失败时抛出异常，控制组件的指标查询失败时记录原因。"""
    control_ns = settings.control_ns
    usage = control_usage(cluster, control_ns)
    current: PlatformSnapshot = {"mode": "missing", "hpas": [], "controller": None, "replicas": {},
                                 "controlUsage": usage, "metricsApiInstalled": None}
    try:
        current["metricsApiInstalled"] = bool(cluster.apiservice("v1beta1.metrics.k8s.io"))
    except (KubernetesError, OSError, ValueError) as error:
        # 读取失败无法证明 API 未安装。保留其余现场，核验时由当前模式决定是否必需。
        current["metricsApiError"] = str(error) or type(error).__name__
    if not cluster.get_optional("namespace", namespace):
        return current
    workloads = cluster.get("deployments", namespace=namespace)["items"]
    stateful = cluster.get("statefulsets", namespace=namespace)["items"]
    # 从同一组现场对象同时派生模式与明细，避免再次读取时恰好遇到控制权切换。
    hpas, obj, pods = read_control_resources(cluster, namespace, control_ns, settings.controller)
    controller = controller_snapshot(cluster, control_ns, obj, pods)
    controller["usage"] = [row for row in usage["samples"]
                           if row["namespace"] == control_ns and row["pod"].startswith(settings.controller + "-")]
    replicas = {item["metadata"]["name"]: replica_counts(item) for item in workloads + stateful}
    current["mode"] = control_mode_from_resources(hpas, obj, pods, settings.targets)
    current["hpas"] = [{
        "name": item["metadata"]["name"],
        "target": item["spec"]["scaleTargetRef"]["name"],
        "desired": item.get("status", {}).get("desiredReplicas"),
        "current": item.get("status", {}).get("currentReplicas"),
        "conditions": item.get("status", {}).get("conditions", []),
    } for item in hpas]
    current["controller"] = controller
    current["replicas"] = replicas
    return current


def _controller_problems(snapshot: Mapping) -> list[str]:
    """只检查控制器当前能否工作。完整配置和镜像校验留给部署流程。"""
    problems = []
    if snapshot["mode"] == "hpa":
        for item in snapshot["hpas"]:
            conditions = {c["type"]: c["status"] for c in item["conditions"]}
            if item["desired"] is None or any(conditions.get(k) != "True" for k in ("AbleToScale", "ScalingActive")):
                problems.append(f"{item['name']} not active")
    elif snapshot["mode"] == "autoscaler":
        controller = snapshot["controller"]
        if not (controller["desired"] == controller["actual"] == controller["ready"] == 1
                and len(controller["pods"]) == 1 and controller["healthy"] and controller["lastSuccessAt"]):
            problems.append(controller.get("error", "Expected a single healthy controller"))
        expected = snapshot["recordedState"].get("controllerConfigSha256")
        if not expected or controller["configSha256"] != expected:
            problems.append("Controller configuration differs from deployment record")
    return problems


def check_status(snapshot: Mapping, catalog: Catalog, *, budget: Mapping | None, targets: Sequence[str],
                 nodes_ready: bool, claims: Mapping[str, str], endpoints: Mapping[str, int | None],
                 metrics_available: bool, errors: Mapping[str, str]) -> dict[str, dict]:
    """只判断这一轮读取的事实。手动伸缩后按当前期望副本核验，不要求复原部署基线。"""
    mode = snapshot["mode"]
    checks: dict[str, dict] = {}

    def check(key: str, problems: list[str]) -> None:
        reason = errors.get(key) or ", ".join(problems)
        if key == "metrics" and mode == "fixed" and reason:
            checks[key] = {"passed": True, "warning": reason}
        else:
            checks[key] = {"passed": False, "reason": reason} if reason else {"passed": True}

    recorded = snapshot["recordedState"]
    check("cluster", [] if nodes_ready else ["Cluster nodes unavailable"])
    ownership = []
    if mode not in ("fixed", "hpa", "autoscaler"):
        ownership.append(f"Unavailable control mode: {mode}")
    if recorded.get("phase") != "ready" or recorded.get("mode") != mode:
        ownership.append(f"Recorded mode={recorded.get('mode')} phase={recorded.get('phase')}")
    check("ownership", ownership)
    if mode == "missing":
        return checks

    replicas = snapshot["replicas"]
    workloads = []
    for name in sorted(catalog.workload_names):
        counts = replicas.get(name)
        if counts is None:
            workloads.append(f"{name} missing")
        elif not (counts["desired"] > 0 and counts["desired"] == counts["actual"] == counts["ready"]):
            workloads.append(f"{name} desired={counts['desired']} actual={counts['actual']} ready={counts['ready']}")
    check("workloads", workloads)
    expected_claims = [volume["claim"] for volume in catalog.restore_volumes]
    check("storage", [f"{claim} {claims.get(claim, 'missing')}"
                      for claim in expected_claims if claims.get(claim) != "Bound"])
    endpoint_problems = []
    for name in catalog.business_services:
        count = endpoints.get(name)
        if not count:
            detail = errors.get(f"endpoints/{name}") or ("missing" if count is None else "no ready addresses")
            endpoint_problems.append(f"{name} {detail}")
    check("endpoints", endpoint_problems)
    check("budget", [] if budget and budget["passed"] else [(budget or {}).get("reason", "Budget unavailable")])
    # metrics_available 仅遍历已存在的非终止 Pod。没有实例时也不能声称目标指标可用。
    missing = [f"{name} has no ready Pod" for name in targets if not replicas.get(name, {}).get("ready")]
    check("metrics", missing if metrics_available else ["Metrics API or target Pod metrics unavailable"])
    if mode in ("autoscaler", "hpa"):
        check("controller", _controller_problems(snapshot))
    return checks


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
    reason: NotRequired[str]
    observedAt: str
    businessQuota: dict
    controlReserved: dict
    nodeResources: list
    categories: dict[str, list]
    parameters: dict
    controlUsage: dict
    note: str


def read_budget(cluster: Cluster, settings: ProjectSettings, catalog: Catalog, *, usage: dict | None = None,
                on_resources: Callable[[Mapping], object] | None = None) -> BudgetSnapshot:
    """核对工作节点的资源预算，并单独报告控制组件的实际用量。

    可通过回调保存校验前的原始资源快照。超预算时保留明细，由调用方决定是否中止。
    """
    namespace, control_ns = catalog.namespace, settings.control_ns
    data = cluster.read_resources(namespace=namespace, deployments=catalog.business_services)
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
    failures = [f"Shared {key} budget cannot fit" for key in available
                if quantity(quota["requests." + key]) + quantity(reserved[key]) + other[key] > available[key]]
    report: BudgetSnapshot = {
        "passed": not failures, "observedAt": datetime.now(timezone.utc).isoformat(),
        "businessQuota": quota, "controlReserved": reserved,
        "nodeResources": data["nodeResources"], "categories": categories,
        "parameters": reported_parameters(settings.params),
        "controlUsage": control_usage(cluster, control_ns) if usage is None else usage,
        "note": "Control reservation is counted once; requests budget is not actual usage. Formal parameters await S0.",
    }
    if failures:
        report["reason"] = ", ".join(failures)
    return report
