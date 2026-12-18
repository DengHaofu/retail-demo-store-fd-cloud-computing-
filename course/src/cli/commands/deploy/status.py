"""按 status 命令的参数查询平台状态或启动验收，并按需生成预算报告。"""
from __future__ import annotations

from collections.abc import Sequence

from lib.kubernetes import quantity
from cli.services import state

from . import DeployContext, command_run


def snapshot(env: DeployContext) -> dict:
    """调用状态服务，返回包含当前模式和原始部署记录的诊断快照。"""
    return state.diagnostic_snapshot(env.cluster, env.settings, env.namespace, env.state)


def budget_snapshot(env: DeployContext) -> dict:
    report = state.read_budget(env.cluster, env.settings, env.catalog(),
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
    env.write_text("budget.md", "\n".join(lines) + "\n")
    env.save("budget", report)
    return dict(report)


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
