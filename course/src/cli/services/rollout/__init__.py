"""提供部署规划、执行、核验和副本控制权交接的公共接口。"""
from .baseline import Rollout
from .execution import DeploymentResult, apply_deployment, read_current
from .modes import Control, live_mode, metrics_available, reserve_fixed, set_reservation, stop_controllers
from .planning import Current, DeploymentPlan, plan_deployment
from .verification import VerificationResult, verify_deployment

__all__ = ["Rollout", "Control", "Current", "DeploymentPlan", "DeploymentResult", "VerificationResult",
           "read_current", "plan_deployment", "apply_deployment", "verify_deployment", "live_mode",
           "metrics_available", "stop_controllers", "set_reservation", "reserve_fixed"]
