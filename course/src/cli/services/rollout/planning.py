"""根据一次现场快照和已渲染的规格选择操作，不访问集群或文件。"""
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum

from cli.services import require
from cli.services.manifests import DeploymentSpec
from cli.services.state import INCOMPLETE_RESTORE_PHASES


class Action(Enum):
    INSTALL = "install"
    RECONCILE = "reconcile"
    SWITCH = "switch"
    REUSE = "reuse"


@dataclass(frozen=True)
class Current:
    mode: str
    recorded: Mapping

    def validate(self) -> None:
        require(self.recorded.get("phase") not in INCOMPLETE_RESTORE_PHASES,
                "Restore must complete before deploying")
        require(self.mode in ("missing", "fixed", "hpa", "autoscaler"),
                f"Conflicting controller ownership: {self.mode}")


@dataclass(frozen=True)
class DeploymentPlan:
    spec: DeploymentSpec
    current: Current
    action: Action
    exercise_switch: bool = False


def plan_deployment(spec: DeploymentSpec, current: Current, *,
                    exercise_switch: bool = False) -> DeploymentPlan:
    """只读决策。拒绝冲突或未恢复状态，专项验收总是实际演练切换。"""
    current.validate()
    if exercise_switch:
        require(current.mode != "missing", "Acceptance requires an installed platform")
        action = Action.SWITCH
    elif current.mode == "missing":
        action = Action.INSTALL
    elif current.mode != spec.mode:
        action = Action.SWITCH
    elif spec.mode == "fixed" or any(current.recorded.get(key) != value
                                     for key, value in spec.identity.items()):
        action = Action.RECONCILE
    else:
        action = Action.REUSE
    return DeploymentPlan(spec, current, action, exercise_switch)
