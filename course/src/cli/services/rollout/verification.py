"""为部署流程和独立验收提供统一的最终核验，所有检查通过后才保存成功结果。"""
from cli.services import require
from .baseline import Rollout, VerificationResult, verify_baseline
from .modes import assert_only_owner, autoscaler, hpa


def verify_deployment(ops: Rollout, *, target: str | None = None) -> VerificationResult:
    """核对商城工作负载、控制权归属和模式配置，全程只读访问集群。

    部署时按目标模式核验，等待副本就绪时检查 Lease。独立核验无需持锁。
    核对 B2 的镜像和配置时，部署流程使用本次准备的摘要，独立核验使用已保存的部署记录。
    """
    control = ops.control
    recorded = ops.read_state() if target is None else {}
    require(recorded.get("phase") in (None, "ready"), "Deployment is not in a stable phase")
    result = verify_baseline(ops, check_lease=target is not None)
    mode = result["mode"]
    expected = target if target is not None else recorded.get("mode")
    require(expected is None or expected == mode, "Requested controller ownership not established")
    if mode == "autoscaler":
        autoscaler.verify(control, recorded=recorded if target is None else None)
    else:
        assert_only_owner(control, mode)
        if mode == "hpa":
            hpa.verify(control)
    control.save("verify-result", result)
    return result
