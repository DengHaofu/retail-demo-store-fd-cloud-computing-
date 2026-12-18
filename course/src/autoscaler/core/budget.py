"""先按全量预算计算公平份额，再按本轮实际可用空间核算允许的扩容。"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .demand import Demand, InputError
from .policy import EPSILON, Policy


@dataclass(frozen=True)
class Allocation:
    fair: int
    up_cap: int
    upscaled: int
    floor_warning: str | None
    fair_limited: str | None
    now_limited: str | None


class _Space:
    """可用资源的确定性模拟：配额（命名空间合计）+ 逐节点余量。"""

    def __init__(self, nodes: Mapping[str, Sequence[float]], quota: Sequence[float | None] | None) -> None:
        self.nodes = {name: [float(cpu), float(memory)] for name, (cpu, memory) in sorted(nodes.items())}
        self.quota = None if quota is None else [None if q is None else float(q) for q in quota]

    def _quota_block(self, cpu: float, memory: float) -> str | None:
        if self.quota is None:
            return None
        if self.quota[0] is not None and self.quota[0] + EPSILON < cpu:
            return "quota-cpu"
        if self.quota[1] is not None and self.quota[1] + EPSILON < memory:
            return "quota-memory"
        return None

    def _pick_node(self, cpu: float, memory: float) -> str | None:
        fits = [(free[0], free[1], name) for name, free in self.nodes.items()
                if free[0] + EPSILON >= cpu and free[1] + EPSILON >= memory]
        if not fits:
            return None
        # Most free CPU first, then most free memory, then name (spreads like LeastAllocated).
        fits.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return fits[0][2]

    def _node_block(self, cpu: float, memory: float) -> str:
        if not self.nodes:
            return "no-schedulable-node"
        if not any(free[0] + EPSILON >= cpu for free in self.nodes.values()):
            return "node-cpu"
        if not any(free[1] + EPSILON >= memory for free in self.nodes.values()):
            return "node-memory"
        return "node-fragmentation"

    def take_quota(self, cpu: float, memory: float) -> None:
        if self.quota is not None:
            if self.quota[0] is not None:
                self.quota[0] -= cpu
            if self.quota[1] is not None:
                self.quota[1] -= memory

    def take_node(self, cpu: float, memory: float) -> bool:
        node = self._pick_node(cpu, memory)
        if node is None:
            return False
        self.nodes[node][0] -= cpu
        self.nodes[node][1] -= memory
        return True

    def place(self, cpu: float, memory: float) -> str | None:
        """放置一个新 Pod（需要配额与某个节点同时放得下）；返回阻塞原因或 None。"""
        blocked = self._quota_block(cpu, memory)
        if blocked:
            return blocked
        if not self.take_node(cpu, memory):
            return self._node_block(cpu, memory)
        self.take_quota(cpu, memory)
        return None


def _nodes(resources: Mapping[str, object], *, include_targets: bool) -> dict[str, tuple[float, float]]:
    nodes = resources.get("nodes")
    if not isinstance(nodes, Sequence):
        raise InputError("resources.nodes missing")
    result: dict[str, tuple[float, float]] = {}
    for node in nodes:
        if not isinstance(node, Mapping):
            raise InputError("resources.nodes: entries must be objects")
        try:
            cpu = float(node["freeCpuMilli"])
            memory = float(node["freeMemoryMi"])
            if include_targets:
                cpu += float(node.get("targetCpuMilli", 0))
                memory += float(node.get("targetMemoryMi", 0))
            result[str(node["name"])] = (cpu, memory)
        except (KeyError, TypeError, ValueError) as error:
            raise InputError(f"resources.nodes: bad entry ({error})") from error
    return result


def _quota(resources: Mapping[str, object], *, include_targets: bool) -> list[float | None] | None:
    quota = resources.get("quota")
    if quota is None:
        return None
    if not isinstance(quota, Mapping):
        raise InputError("resources.quota must be an object or null")

    def free(kind: str, unit: str) -> float | None:
        hard = quota.get(f"hard{kind}{unit}")
        if hard is None:
            return None
        value = float(hard) - float(quota.get(f"used{kind}{unit}", 0))
        if include_targets:
            value += float(quota.get(f"targetUsed{kind}{unit}", 0))
        return value

    return [free("Cpu", "Milli"), free("Memory", "Mi")]


def _pressure(load: float, granted: int) -> float:
    return math.inf if granted <= 0 else load / granted


def _water_fill(policy: Policy, space: _Space, demands: Mapping[str, Demand],
                start: Mapping[str, int], cap: Mapping[str, int]) -> tuple[dict[str, int], dict[str, str]]:
    """每次将一个副本分给单位副本压力最大的服务。压力相等时 max 选中配置顺序靠前者。"""
    granted = dict(start)
    limited: dict[str, str] = {}
    active = [name for name in policy.names if granted[name] < cap[name]]
    while active:
        pick = max(active, key=lambda name: _pressure(demands[name].load, granted[name]))
        state = demands[pick].state
        blocked = space.place(state.pod_cpu, state.pod_memory)
        if blocked:
            limited[pick] = blocked
            active.remove(pick)
            continue
        granted[pick] += 1
        if granted[pick] >= cap[pick]:
            active.remove(pick)
    return granted, limited


def allocate(policy: Policy, resources: Mapping[str, object],
             demands: Mapping[str, Demand]) -> dict[str, Allocation]:
    """模拟两个预算视图，保留各自的受限原因，等资源实际释放后才允许复用。"""
    # 全部份额含目标服务已占用的资源，优先保留最低保障和受保护的副本。
    total = _Space(_nodes(resources, include_targets=True), _quota(resources, include_targets=True))
    floor_warnings: dict[str, str] = {}
    floors = {name: demands[name].floor for name in policy.names}
    want = {name: demands[name].want for name in policy.names}
    for service in policy.services:
        state = demands[service.name].state
        for index in range(floors[service.name]):
            blocked = total.place(state.pod_cpu, state.pod_memory)
            if blocked:
                kind = "minimum" if index < service.min_replicas else "protected"
                floor_warnings[service.name] = f"{kind} replicas exceed budget ({blocked}); {kind} kept anyway"
                break
    fair, fair_limited = _water_fill(policy, total, demands, floors, want)

    # 已创建但未调度的 Pod 只需预留节点。尚未创建的 Pod 还需预留配额。
    now_space = _Space(_nodes(resources, include_targets=False), _quota(resources, include_targets=False))
    for name in policy.names:
        state = demands[name].state
        for _ in range(max(0, state.created - state.scheduled)):
            now_space.take_node(state.pod_cpu, state.pod_memory)
        for _ in range(max(0, state.desired - state.created)):
            now_space.take_quota(state.pod_cpu, state.pod_memory)
            now_space.take_node(state.pod_cpu, state.pod_memory)
    start = {name: demands[name].state.desired for name in policy.names}
    up_cap = {name: max(start[name], min(fair[name], start[name] + policy.up_max_step)) for name in policy.names}
    upscaled, now_limited = _water_fill(policy, now_space, demands, start, up_cap)
    return {
        name: Allocation(
            fair=fair[name], up_cap=up_cap[name], upscaled=upscaled[name],
            floor_warning=floor_warnings.get(name), fair_limited=fair_limited.get(name),
            now_limited=now_limited.get(name),
        )
        for name in policy.names
    }
