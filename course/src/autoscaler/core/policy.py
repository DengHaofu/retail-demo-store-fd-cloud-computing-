"""校验并规范化容量策略，保留配置顺序作为分配优先级相同的裁决依据。"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

POLICY_VERSION = "b2-capacity-v1"
EPSILON = 1e-9


class ParameterError(ValueError):
    """策略参数缺失或非法 / policy parameters missing or invalid."""


@dataclass(frozen=True)
class ServicePolicy:
    name: str
    min_replicas: int
    max_replicas: int
    qps_per_pod: float | None
    cpu_target_utilization: float


@dataclass(frozen=True)
class Policy:
    services: tuple[ServicePolicy, ...]
    tolerance: float
    stale_seconds: float
    up_max_step: int
    down_max_step: int
    down_stabilization_seconds: float

    @property
    def names(self) -> list[str]:
        return [service.name for service in self.services]


def _number(data: Mapping[str, object], key: str, where: str, *, minimum: float,
            integer: bool = False) -> float | int:
    if key not in data:
        raise ParameterError(f"{where}: missing '{key}'")
    value = data[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ParameterError(f"{where}.{key}: expected a number, got {value!r}")
    if integer and not isinstance(value, int):
        raise ParameterError(f"{where}.{key}: expected an integer, got {value!r}")
    if value < minimum:
        raise ParameterError(f"{where}.{key}: must be >= {minimum}, got {value!r}")
    return value


def _section(data: Mapping[str, object], key: str, where: str) -> Mapping[str, object]:
    value = data.get(key)
    if not isinstance(value, Mapping):
        raise ParameterError(f"{where}: '{key}' must be an object")
    return value


def parse_policy(parameters: Mapping[str, object] | Policy) -> Policy:
    """校验并规范化策略参数，所有阈值都取自配置。"""
    if isinstance(parameters, Policy):
        return parameters
    if not isinstance(parameters, Mapping):
        raise ParameterError("policy must be an object")
    raw_services = parameters.get("services")
    if not isinstance(raw_services, Sequence) or isinstance(raw_services, (str, bytes)) or not raw_services:
        raise ParameterError("policy.services must be a non-empty list")
    services: list[ServicePolicy] = []
    for index, item in enumerate(raw_services):
        where = f"policy.services[{index}]"
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str) or not item["name"]:
            raise ParameterError(f"{where}: needs a non-empty 'name'")
        minimum = int(_number(item, "minReplicas", where, minimum=1, integer=True))
        maximum = int(_number(item, "maxReplicas", where, minimum=1, integer=True))
        if maximum < minimum:
            raise ParameterError(f"{where}: maxReplicas < minReplicas")
        # 显式 null 表示关闭 QPS 信号，缺少字段仍按配置错误处理。
        qps = None
        if "qpsPerPod" not in item or item["qpsPerPod"] is not None:
            qps = float(_number(item, "qpsPerPod", where, minimum=EPSILON))
        target = float(_number(item, "cpuTargetUtilization", where, minimum=EPSILON))
        if target > 1.0:
            raise ParameterError(f"{where}.cpuTargetUtilization: must be in (0, 1]")
        services.append(ServicePolicy(str(item["name"]), minimum, maximum, qps, target))
    names = [service.name for service in services]
    if len(set(names)) != len(names):
        raise ParameterError("policy.services: duplicate service names")
    up = _section(parameters, "scaleUp", "policy")
    down = _section(parameters, "scaleDown", "policy")
    tolerance = float(_number(parameters, "tolerance", "policy", minimum=0))
    if tolerance >= 1:
        raise ParameterError("policy.tolerance: must be < 1")
    return Policy(
        services=tuple(services),
        tolerance=tolerance,
        stale_seconds=float(_number(parameters, "staleSeconds", "policy", minimum=1)),
        up_max_step=int(_number(up, "maxStep", "policy.scaleUp", minimum=1, integer=True)),
        down_max_step=int(_number(down, "maxStep", "policy.scaleDown", minimum=1, integer=True)),
        down_stabilization_seconds=float(_number(down, "stabilizationSeconds", "policy.scaleDown",
                                                 minimum=0)),
    )
