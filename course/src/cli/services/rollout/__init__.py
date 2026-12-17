"""部署、验收共用同一个控制权交接流程。"""
from __future__ import annotations

from dataclasses import dataclass, replace

from cli.services import require
from cli.services.manifests import DeploymentSpec

from .baseline import Rollout, VerificationResult, install_baseline, preflight, verify_deployment
from .lab import setup_lab
from .modes import (assert_only_owner, live_mode, moderegistry, set_reservation,
                    stop_controllers)
from .planning import Action, Current, DeploymentPlan, plan_deployment

__all__ = ["Rollout", "Current", "DeploymentPlan", "DeploymentResult", "VerificationResult",
           "read_current", "plan_deployment", "apply_deployment", "verify_deployment"]


@dataclass(frozen=True)
class DeploymentResult:
    identity: dict[str, str]
    verification: VerificationResult
    after: dict | None = None


def read_current(ops: Rollout) -> Current:
    """读取实时控制方与独立操作记录。读取失败直接中止。"""
    return Current(live_mode(ops.control), ops.state())


def _record_identity(ops: Rollout, spec: DeploymentSpec, *, recovered: bool = False) -> None:
    identity = spec.fixed_identity if recovered else spec.identity
    items = spec.baseline if recovered else [*spec.baseline, *spec.mode_objects]
    ops.control.save("rendered-manifest", {"sha256": identity["manifestSha256"], "items": items})
    ops.control.check_lease()
    ops.state("ready", **identity, error=None)


def _handoff(ops: Rollout, spec: DeploymentSpec) -> DeploymentResult:
    control = ops.control
    target = spec.mode
    driver = moderegistry()[target]
    before = ops.snapshot()
    control.check_lease()
    driver.check(control)
    preflight(ops, spec.baseline, switching=True)
    control.cluster.apply(spec.baseline, dry_run=True)
    if target == "hpa":
        control.cluster.apply(spec.mode_objects, dry_run=True)
    control.save("mode-before", before)
    control.check_lease()
    ops.state("switching", requestedMode=target, error=None)
    stopped = False
    try:
        stop_controllers(control)
        stopped = True
        set_reservation(control, target)
        install_baseline(ops, spec.baseline)
        driver.start(control)
        verification = _verify_target(ops, target)
        _record_identity(ops, spec)
        after = {"passed": True, **ops.snapshot()}
        control.save("mode-after", after)
        return DeploymentResult(spec.identity, verification, after)
    except Exception as error:
        # 旧控制方确认退出且新控制方清理成功后才能恢复。保留最初的错误。
        failure = {"requestedMode": target, "error": str(error), "previousStopped": stopped}
        if stopped:
            try:
                control.check_lease()
                stop_controllers(control)
                control.check_lease()
                ops.state("switching", **failure)
                set_reservation(control, "fixed")
                install_baseline(ops, spec.baseline)
                moderegistry()["fixed"].start(control)
                _record_identity(ops, spec, recovered=True)
                failure["recoveredMode"] = "fixed"
            except Exception as recovery:
                failure["recoveryError"] = str(recovery)
        try:
            control.check_lease()
            if "recoveredMode" in failure:
                ops.state("ready", requestedMode="fixed", lastSwitchFailure=failure)
            else:
                ops.state("switch-failed", **failure)
        except Exception as journal:
            failure["stateError"] = str(journal)
        try:
            control.save("switch-failure", failure)
        except Exception as evidence:
            error.add_note(f"Cannot record switch failure: {evidence}")
        raise


def _verify_target(ops: Rollout, target: str) -> VerificationResult:
    assert_only_owner(ops.control, target)
    verification = verify_deployment(ops)
    require(verification["mode"] == target, "Requested controller ownership not established")
    if target == "autoscaler":
        moderegistry()[target].verify(ops.control)
    return verification


def apply_deployment(plan: DeploymentPlan, *, ops: Rollout) -> DeploymentResult:
    """复核现场后按计划写入并验证。拒绝过期计划；切换失败即使恢复成功仍抛出原异常。"""
    spec = plan.spec
    control = replace(ops.control, b2=spec.b2,
                      hpas=tuple(spec.mode_objects) if spec.mode == "hpa" else ())
    ops = replace(ops, control=control, locked=spec.images)
    control.check_lease()
    require(read_current(ops) == plan.current, "Platform changed since deployment was planned")
    if plan.action == Action.INSTALL:
        control.check_lease()
        ops.ensure_namespace(control.namespace)
    if not plan.exercise_switch:
        setup_lab(control)
    if plan.action == Action.REUSE:
        moderegistry()[spec.mode].check(control)
    elif plan.action == Action.INSTALL or (plan.action == Action.RECONCILE and spec.mode == "fixed"):
        if spec.mode == "autoscaler":
            moderegistry()[spec.mode].check(control)
        preflight(ops, spec.baseline)
        set_reservation(control, "fixed")
        install_baseline(ops, spec.baseline)
        moderegistry()["fixed"].start(control)
        if spec.mode != "fixed":
            return _handoff(ops, spec)
    else:
        return _handoff(ops, spec)
    verification = _verify_target(ops, spec.mode)
    _record_identity(ops, spec)
    return DeploymentResult(spec.identity, verification)
