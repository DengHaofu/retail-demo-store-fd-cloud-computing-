"""部署用例编排。命令负责互斥、证据和可选冒烟，交接顺序由 rollout 维护。"""
from __future__ import annotations

from cli.services import images, manifests, rollout

from . import DeployContext, command_run, mode_name, probes, require, status
from .operations import deployment, live_mode


def _apply(env: DeployContext, target: str, *, exercise_switch: bool = False) -> tuple[rollout.DeploymentResult, images.PreparedImages]:
    ops = deployment(env)
    current = rollout.read_current(ops)
    current.validate()
    prepared = images.prepare_images(ops.control.tools, mode=target, reuse_retail=exercise_switch)
    spec = manifests.render_manifest(target, prepared, catalog=ops.catalog, control=ops.control,
                                     version=str(env.upstream["tag"]))
    env.save("rendered", spec.baseline)
    plan = rollout.plan_deployment(spec, current, exercise_switch=exercise_switch)
    return rollout.apply_deployment(plan, ops=ops), prepared


def switch(env: DeployContext, target: str) -> dict:
    """验收在已持有的 Lease 内演练实际切换，复用已安装的实验台和商城镜像。"""
    result, _ = _apply(env, mode_name(target), exercise_switch=True)
    require(result.after is not None, "Missing mode-after snapshot")
    return result.after


def verify(env: DeployContext) -> dict:
    return rollout.verify_deployment(deployment(env))


def run(*, mode: str = "fixed", smoke: bool = False) -> dict:
    return command_run("deploy", lambda env: _run(env, mode=mode, smoke=smoke))


def _run(env: DeployContext, *, mode: str, smoke: bool) -> dict:
    target = mode_name(mode)
    require(not smoke or target != "autoscaler", "--smoke requires fixed or hpa mode")
    with env.mutation():
        env.validate_cluster()
        result, prepared = _apply(env, target)
        budget = status.budget_snapshot(env)
        shopping = None
        if smoke:
            env.check_lease()
            require(live_mode(env) == target, "Shopping smoke requires a stable mode")
            shopping = probes.smoke(env)
        return {
            **result.identity,
            "images": prepared["images"],
            "evidence": env.evidence_rel(),
            "verification": result.verification,
            "budget": budget,
            "smoke": shopping,
        }
