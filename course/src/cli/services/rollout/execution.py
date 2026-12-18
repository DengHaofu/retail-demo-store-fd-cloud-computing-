"""执行部署计划，处理模式切换期间的控制权交接和失败恢复。"""
from __future__ import annotations

from dataclasses import dataclass, replace

from cli.services import require
from cli.services.manifests import DeploymentSpec

from .baseline import Rollout, install_baseline, preflight
from .lab import setup_lab
from .modes import live_mode, moderegistry, set_reservation, stop_controllers
from .planning import Action, Current, DeploymentPlan
from .verification import VerificationResult, verify_deployment


@dataclass(frozen=True)
class DeploymentResult:
    identity: dict[str, str]
    verification: VerificationResult
    after: dict | None = None


def read_current(ops: Rollout) -> Current:
    """分别读取当前副本控制模式和已保存的操作记录，任一读取失败就中止。"""
    return Current(live_mode(ops.control), ops.read_state())


def _record_identity(ops: Rollout, spec: DeploymentSpec, *, recovered: bool = False) -> None:
    identity = spec.fixed_identity if recovered else spec.identity
    items = spec.baseline if recovered else [*spec.baseline, *spec.mode_objects]
    ops.control.save("rendered-manifest", {"sha256": identity["manifestSha256"], "items": items})
    ops.control.check_lease()
    ops.record_phase("ready", **identity, error=None)


def _handoff(ops: Rollout, spec: DeploymentSpec, *, baseline_installed: bool = False) -> DeploymentResult:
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
    ops.record_phase("switching", requestedMode=target, error=None)
    stopped = False
    try:
        stop_controllers(control)
        stopped = True
        set_reservation(control, target)
        # 仅首次安装在同一租约下刚验证过基线。切换和失败恢复仍需重新安装。
        if not baseline_installed:
            install_baseline(ops, spec.baseline)
        driver.start(control)
        verification = verify_deployment(ops, target=target)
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
                ops.record_phase("switching", **failure)
                set_reservation(control, "fixed")
                install_baseline(ops, spec.baseline)
                moderegistry()["fixed"].start(control)
                verify_deployment(ops, target="fixed")
                _record_identity(ops, spec, recovered=True)
                failure["recoveredMode"] = "fixed"
            except Exception as recovery:
                failure["recoveryError"] = str(recovery)
        try:
            control.check_lease()
            if "recoveredMode" in failure:
                ops.record_phase("ready", requestedMode="fixed", lastSwitchFailure=failure)
            else:
                ops.record_phase("switch-failed", **failure)
        except Exception as journal:
            failure["stateError"] = str(journal)
        try:
            control.save("switch-failure", failure)
        except Exception as evidence:
            error.add_note(f"Cannot record switch failure: {evidence}")
        raise


def apply_deployment(plan: DeploymentPlan, *, ops: Rollout) -> DeploymentResult:
    """执行前核对当前状态，拒绝过期的部署计划。若切换失败，即使成功恢复 fixed 也会抛出原始异常。"""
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
            return _handoff(ops, spec, baseline_installed=True)
    else:
        return _handoff(ops, spec)
    verification = verify_deployment(ops, target=spec.mode)
    _record_identity(ops, spec)
    return DeploymentResult(spec.identity, verification)
