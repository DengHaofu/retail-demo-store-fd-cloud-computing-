"""在持有操作锁期间执行部署，保存证据，并按需运行购物流程冒烟测试。"""
from __future__ import annotations

from cli.services import images, manifests, probes, require, rollout
from cli.services.shared.settings import mode_name

from . import DeployContext, command_run, status
from .operations import deployment, image_tools, live_mode, probe_tools


def _apply(env: DeployContext, target: str) -> tuple[rollout.DeploymentResult, images.PreparedImages]:
    tools = image_tools(env)
    ops = deployment(env, tools)
    current = rollout.read_current(ops)
    current.validate()
    prepared = images.prepare_images(tools, mode=target)
    spec = manifests.render_manifest(target, prepared, catalog=ops.catalog, control=ops.control,
                                     version=str(env.settings.upstream["tag"]))
    env.save("rendered", spec.baseline)
    plan = rollout.plan_deployment(spec, current)
    return rollout.apply_deployment(plan, ops=ops), prepared


def run(*, mode: str = "fixed", smoke: bool = False) -> dict:
    return command_run("deploy", lambda env: _run(env, mode=mode, smoke=smoke))


def _run(env: DeployContext, *, mode: str, smoke: bool) -> dict:
    target = mode_name(mode)
    require(not smoke or target != "autoscaler", "--smoke requires fixed or hpa mode")
    with env.mutation():
        env.validate_cluster()
        result, prepared = _apply(env, target)
        budget = status.budget_snapshot(env)
        require(budget["passed"], budget.get("reason", "Shared budget cannot fit"))
        shopping = None
        if smoke:
            env.check_lease()
            require(live_mode(env) == target, "Shopping smoke requires a stable mode")
            shopping = probes.smoke(probe_tools(env))
        return {
            **result.identity,
            "images": prepared["images"],
            "evidence": env.evidence_rel(),
            "verification": result.verification,
            "budget": budget,
            "smoke": shopping,
        }
