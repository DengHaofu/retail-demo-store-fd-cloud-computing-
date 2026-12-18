"""查询平台状态和预算，可选只读核验。两种入口均不获取操作锁。"""
from __future__ import annotations

from collections.abc import Callable

from lib.kubernetes import quantity
from cli.services import ServiceError, state
from cli.services.shared.resources import endpoint_count

from . import DeployContext, command_run, operations


def snapshot(env: DeployContext) -> dict:
    """调用状态服务，返回包含当前模式和原始部署记录的诊断快照。"""
    return state.diagnostic_snapshot(env.cluster, env.settings, env.namespace, env.state)


def budget_snapshot(env: DeployContext, *, usage: dict | None = None) -> dict:
    report = state.read_budget(env.cluster, env.settings, env.catalog(), usage=usage,
                               on_resources=lambda data: env.save("resources", data))
    lines = ["# T01 resource budget snapshot", "", "Observed UTC: " + report["observedAt"], "",
             "Source: index.json, lab/control-plane.json, cluster.json, rendered quota, live Node/Pod requests; not actual usage.", "",
             "| Node | Allocatable CPU m | Committed CPU m | Free CPU m | Allocatable Mi | Committed Mi | Free Mi |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for node in report["nodeResources"]:
        lines.append("| " + " | ".join([
            node["name"], node["allocatableCpuMilli"], node["committedCpuMilli"], node["freeCpuMilli"],
            str(quantity(node["allocatableMemoryBytes"]) / 1024**2),
            str(quantity(node["committedMemoryBytes"]) / 1024**2),
            str(quantity(node["freeMemoryBytes"]) / 1024**2),
        ]) + " |")
    lines += ["", "| Category | Pod | Node | CPU m | Memory Mi |", "| --- | --- | --- | ---: | ---: |"]
    for category, pods in report["categories"].items():
        for pod in pods:
            lines.append(f"| {category} | {pod['name']} | {pod['node']} | {pod['cpuMilli']} | {pod['memoryMi']} |")
    if not report["passed"]:
        lines += ["", "Budget check failed: " + report["reason"]]
    env.write_text("budget.md", "\n".join(lines) + "\n")
    env.save("budget", report)
    return dict(report)


def run(*, check: bool = False) -> dict:
    return command_run("status-check" if check else "status", lambda env: _run(env, check=check))


def _run(env: DeployContext, *, check: bool) -> dict:
    try:
        current = snapshot(env)
    except Exception as error:
        if check:
            env.save("checks", {"snapshot": {"passed": False, "reason": str(error)}})
        raise
    env.save("snapshot", current)
    installed = current["mode"] != "missing"
    if not check:
        budget = budget_snapshot(env, usage=current["controlUsage"]) if installed else None
        return {**current, "budget": budget}

    errors: dict[str, str] = {}

    def read(key: str, fetch: Callable):
        # 单项读取失败时保留其他检查结果，避免把缺失的必要数据判为正常。
        try:
            return fetch()
        except Exception as error:
            errors[key] = str(error) or type(error).__name__
            return None

    catalog = env.catalog()
    nodes = read("cluster", env.validate_cluster)
    budget = None
    claims = {}
    endpoints = {}
    metrics = False
    if installed:
        budget = read("budget", lambda: budget_snapshot(env, usage=current["controlUsage"]))
        pvcs = read("storage", lambda: env.cluster.get("pvc", namespace=env.namespace)["items"])
        for pvc in pvcs or []:
            metadata = pvc["metadata"]
            claims[metadata["name"]] = ("terminating" if metadata.get("deletionTimestamp")
                                        else pvc.get("status", {}).get("phase", "unknown"))
        for name in catalog.business_services:
            endpoints[name] = read(f"endpoints/{name}", lambda name=name: endpoint_count(env.cluster, env.namespace, name))
        if current["metricsApiInstalled"]:
            metrics = read("metrics", lambda: operations.metrics_available(env))
        elif "metricsApiError" in current:
            errors["metrics"] = current["metricsApiError"]
    checks = state.check_status(current, catalog, budget=budget, targets=env.settings.targets,
                                nodes_ready=bool(nodes), claims=claims,
                                endpoints=endpoints, metrics_available=bool(metrics), errors=errors)
    env.save("checks", checks)
    failed = [key for key, result in checks.items() if not result["passed"]]
    if failed:
        raise ServiceError("Platform not ready: " + ", ".join(failed))
    return {**current, "budget": budget, "passed": True, "checks": checks}
