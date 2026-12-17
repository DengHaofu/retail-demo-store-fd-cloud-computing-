"""状态快照、资源预算表与 `status --check` 入口。"""
from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

from lib.config import ConfigError
from lib.kubernetes import effective_requests, quantity, read_resources

from . import DeployContext, command_run, require, utc
from .modes import autoscaler, control_usage, live_mode


def snapshot(env: DeployContext) -> dict:
    """当前模式、副本、HPA/控制器与指标快照；只读。"""
    if not env.cluster.get_optional("namespace", env.namespace):
        return {"mode": "missing", "recordedState": {}, "hpas": [], "controller": None,
                "replicas": {}, "controlUsage": control_usage(env),
                "metricsApiInstalled": bool(env.cluster.apiservice("v1beta1.metrics.k8s.io"))}
    workloads = env.cluster.get("deployments", namespace=env.namespace)["items"]
    stateful = env.cluster.get("statefulsets", namespace=env.namespace)["items"]
    hpas = env.cluster.get("hpa", namespace=env.namespace)["items"]
    controller = autoscaler.status(env)["controller"]
    usage = control_usage(env)
    controller["usage"] = [row for row in usage["samples"]
                           if row["namespace"] == env.control_ns and row["pod"].startswith(env.controller + "-")]
    replicas = {}
    for workload in workloads + stateful:
        replicas[workload["metadata"]["name"]] = {
            "desired": workload["spec"].get("replicas", 1),
            "actual": workload.get("status", {}).get("replicas", 0),
            "ready": workload.get("status", {}).get("readyReplicas", 0),
        }
    return {
        "mode": live_mode(env),
        "recordedState": env.state(),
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
        "metricsApiInstalled": bool(env.cluster.apiservice("v1beta1.metrics.k8s.io")),
    }


def _reported_parameters(env: DeployContext) -> dict:
    params = {mode: env.params(mode) for mode in ("fixed", "hpa")}
    try:
        params["autoscaler"] = env.params("autoscaler")
    except ConfigError as error:
        # A broken local B2 file must not block diagnostics or switching back to B0/B1.
        params["autoscaler"] = {"unavailable": str(error)}
    return params


def budget_snapshot(env: DeployContext) -> dict:
    """按实时 Node/Pod requests 生成资源预算表（不是实际用量）。"""
    data = read_resources(kubeconfig=env.kubeconfig_path, context=env.context,
                          namespace=env.namespace, deployments=env.business_services, timeout_seconds=30)
    env.save("resources", data)
    quota_name = str(env.catalog().quota["metadata"]["name"])
    quota = env.cluster.get("resourcequota", quota_name, namespace=env.namespace)["spec"]["hard"]
    categories = {key: [] for key in ("system", "backends", "fixedBusiness", "targets", "control")}
    for pod in data["pods"]:
        if pod["status"]["phase"] in ("Succeeded", "Failed"):
            continue
        namespace = pod["metadata"]["namespace"]
        labels = pod["metadata"].get("labels", {})
        name = labels.get("app.kubernetes.io/name")
        if namespace == env.control_ns:
            category = "control"
        elif namespace != env.namespace:
            category = "system"
        elif labels.get("app.kubernetes.io/component") != "service":
            category = "backends"
        elif name in env.targets:
            category = "targets"
        else:
            category = "fixedBusiness"
        request = effective_requests(pod)
        categories[category].append({
            "name": pod["metadata"]["name"], "uid": pod["metadata"]["uid"],
            "node": pod["spec"].get("nodeName"),
            "cpuMilli": str(request["cpu"] * 1000), "memoryMi": str(request["memory"] / 1024**2),
        })
    workers = [node for node in data["nodes"]
               if "node-role.kubernetes.io/control-plane" not in node["metadata"].get("labels", {})]
    available = {key: sum(quantity(node["status"]["allocatable"][key]) for node in workers)
                 for key in ("cpu", "memory")}
    other = {key: Decimal(0) for key in available}
    for pod in data["pods"]:
        if (pod["metadata"]["namespace"] in (env.namespace, env.control_ns)
                or pod["status"]["phase"] in ("Succeeded", "Failed")
                or pod["spec"].get("nodeName") not in {node["metadata"]["name"] for node in workers}):
            continue
        request = effective_requests(pod)
        other = {key: other[key] + request[key] for key in other}
    for key in available:
        require(quantity(quota["requests." + key]) + quantity(env.control_plane["controlRequests"][key]) + other[key] <= available[key],
                f"Shared {key} budget cannot fit")
    report = {
        "passed": True, "observedAt": utc().isoformat(),
        "businessQuota": quota, "controlReserved": env.control_plane["controlRequests"],
        "nodeResources": data["nodeResources"], "categories": categories,
        "parameters": _reported_parameters(env),
        "controlUsage": control_usage(env),
        "note": "Control reservation is counted once; requests budget is not actual usage. Formal parameters await S0.",
    }
    lines = ["# T01 resource budget snapshot", "", "Observed UTC: " + report["observedAt"], "",
             "Source: index.json, lab/control-plane.json, cluster.json, rendered quota, live Node/Pod requests; not actual usage.", "",
             "| Node | Allocatable CPU m | Committed CPU m | Free CPU m | Allocatable Mi | Committed Mi | Free Mi |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for node in data["nodeResources"]:
        lines.append("| " + " | ".join([
            node["name"], node["allocatableCpuMilli"], node["committedCpuMilli"], node["freeCpuMilli"],
            str(quantity(node["allocatableMemoryBytes"]) / 1024**2),
            str(quantity(node["committedMemoryBytes"]) / 1024**2),
            str(quantity(node["freeMemoryBytes"]) / 1024**2),
        ]) + " |")
    lines += ["", "| Category | Pod | Node | CPU m | Memory Mi |", "| --- | --- | --- | ---: | ---: |"]
    for category, pods in categories.items():
        for pod in pods:
            lines.append(f"| {category} | {pod['name']} | {pod['node']} | {pod['cpuMilli']} | {pod['memoryMi']} |")
    env.write_text("budget.md", "\n".join(lines) + "\n")
    return env.save("budget", report)  # type: ignore[return-value]


def run(*, check: bool = False, checks: Sequence[str] | None = None) -> dict:
    return command_run("status-check" if check else "status",
                       lambda env: _run(env, check=check, checks=checks))


def _run(env: DeployContext, *, check: bool, checks: Sequence[str] | None) -> dict:
    if check:
        from .selfcheck import check as run_checks
        result = run_checks(env, checks)
        payload = {"mode": "checked", **result, "evidence": env.evidence_rel()}
    else:
        current = snapshot(env)
        budget = budget_snapshot(env) if current["mode"] != "missing" else None
        payload = {**current, "budget": budget, "evidence": env.evidence_rel()}
    env.save("result", {"passed": True, **payload})
    return payload
