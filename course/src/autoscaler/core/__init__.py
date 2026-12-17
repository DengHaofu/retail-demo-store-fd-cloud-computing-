"""纯容量计算，不访问网络、文件或系统时钟。

Pure capacity decision. No network, no files, no system clock: `now` is passed
in explicitly, so the same inputs and parameters always give the same output.

Decision pipeline for one cycle (see course/docs/modules/autoscaler.md):

1. demand     per service: QPS / CPU signals -> raw replica need -> candidate
2. stabilize  per service: scale-down stabilization window (HPA-like)  -> want
3. fair share joint:       minimums and protected replicas first, then one replica at a time to the
                           service under highest pressure, inside the budget
                           (quota + per-node placement)                 -> fair
4. final      joint:       scale-downs limited by step; scale-ups limited by
                           step AND by capacity that is free *right now*
                           (resources being released are not spent early) -> final
"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

POLICY_VERSION = "b2-capacity-v1"
EPSILON = 1e-9


class ParameterError(ValueError):
    """策略参数缺失或非法 / policy parameters missing or invalid."""


class InputError(ValueError):
    """决策输入不完整（例如缺少目标服务状态）/ decision input is incomplete."""


# --------------------------------------------------------------------------- parameters


@dataclass(frozen=True)
class ServicePolicy:
    name: str
    min_replicas: int
    max_replicas: int
    qps_per_pod: float | None
    cpu_target_utilization: float


@dataclass(frozen=True)
class Policy:
    services: tuple[ServicePolicy, ...]  # list order is also the deterministic tie-break order
    tolerance: float
    stale_seconds: float
    up_max_step: int
    down_max_step: int
    down_stabilization_seconds: float

    @property
    def names(self) -> list[str]:
        return [service.name for service in self.services]


def _number(data: Mapping[str, object], key: str, where: str, *, minimum: float,
            integer: bool = False, nullable: bool = False) -> float | int | None:
    if key not in data:
        raise ParameterError(f"{where}: missing '{key}'")
    value = data[key]
    if value is None and nullable:
        return None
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
    """校验并规范化策略参数；不使用隐藏默认值 / validate parameters, no hidden defaults."""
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
        minimum = int(_number(item, "minReplicas", where, minimum=1, integer=True))  # type: ignore[arg-type]
        maximum = int(_number(item, "maxReplicas", where, minimum=1, integer=True))  # type: ignore[arg-type]
        if maximum < minimum:
            raise ParameterError(f"{where}: maxReplicas < minReplicas")
        qps = _number(item, "qpsPerPod", where, minimum=EPSILON, nullable=True)
        target = float(_number(item, "cpuTargetUtilization", where, minimum=EPSILON))  # type: ignore[arg-type]
        if target > 1.0:
            raise ParameterError(f"{where}.cpuTargetUtilization: must be in (0, 1]")
        services.append(ServicePolicy(str(item["name"]), minimum, maximum,
                                      None if qps is None else float(qps), target))
    names = [service.name for service in services]
    if len(set(names)) != len(names):
        raise ParameterError("policy.services: duplicate service names")
    up = _section(parameters, "scaleUp", "policy")
    down = _section(parameters, "scaleDown", "policy")
    tolerance = float(_number(parameters, "tolerance", "policy", minimum=0))  # type: ignore[arg-type]
    if tolerance >= 1:
        raise ParameterError("policy.tolerance: must be < 1")
    return Policy(
        services=tuple(services),
        tolerance=tolerance,
        stale_seconds=float(_number(parameters, "staleSeconds", "policy", minimum=1)),  # type: ignore[arg-type]
        up_max_step=int(_number(up, "maxStep", "policy.scaleUp", minimum=1, integer=True)),  # type: ignore[arg-type]
        down_max_step=int(_number(down, "maxStep", "policy.scaleDown", minimum=1, integer=True)),  # type: ignore[arg-type]
        down_stabilization_seconds=float(_number(down, "stabilizationSeconds", "policy.scaleDown",  # type: ignore[arg-type]
                                                 minimum=0)),
    )


# --------------------------------------------------------------------------- inputs


@dataclass(frozen=True)
class ServiceState:
    desired: int      # spec.replicas of the Deployment
    created: int      # pod objects that exist and are not terminating
    scheduled: int    # of those, pods bound to a node
    ready: int        # ready pods (never confused with desired)
    terminating: int  # pods being deleted (resources not yet released)
    pod_cpu: float    # millicores requested by ONE pod (from the pod template)
    pod_memory: float  # MiB requested by ONE pod


def _service_state(resources: Mapping[str, object], name: str) -> ServiceState:
    services = resources.get("services")
    if not isinstance(services, Mapping) or not isinstance(services.get(name), Mapping):
        raise InputError(f"resources.services.{name} missing")
    data = services[name]
    try:
        state = ServiceState(
            desired=int(data["desired"]), created=int(data["created"]),
            scheduled=int(data["scheduled"]), ready=int(data["ready"]),
            terminating=int(data.get("terminating", 0)),
            pod_cpu=float(data["podCpuMilli"]), pod_memory=float(data["podMemoryMi"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise InputError(f"resources.services.{name}: bad field ({error})") from error
    if state.desired < 0 or state.pod_cpu < 0 or state.pod_memory < 0:
        raise InputError(f"resources.services.{name}: negative values")
    return state


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _signal(sample: object, now: datetime, stale_seconds: float) -> dict[str, object]:
    """校验信号并保留数据时间与实测窗口。缺失时不推算周期或补零。"""
    if not isinstance(sample, Mapping):
        return {"value": None, "valid": False, "reason": "missing", "at": None,
                "windowSeconds": None, "ageSeconds": None}
    value = sample.get("value")
    at = _parse_time(sample.get("at"))
    result: dict[str, object] = {"value": value, "valid": False, "reason": sample.get("reason"),
                                 "at": sample.get("at"), "windowSeconds": sample.get("windowSeconds"),
                                 "ageSeconds": None}
    if not sample.get("valid"):
        result["reason"] = sample.get("reason") or "reported invalid"
        return result
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0 or math.isnan(value):
        result["reason"] = f"bad value {value!r}"
        return result
    if at is None:
        result["reason"] = "missing or naive timestamp"
        return result
    age = (now - at).total_seconds()
    result["ageSeconds"] = round(age, 3)
    if age > stale_seconds:
        result["reason"] = f"stale: {age:.0f}s > {stale_seconds:.0f}s"
        return result
    result.update(valid=True, reason=None, value=float(value))
    return result


# --------------------------------------------------------------------------- step 1: demand


def _demand(policy: Policy, service: ServicePolicy, state: ServiceState,
            sample: Mapping[str, object], now: datetime) -> dict[str, object]:
    reasons: list[str] = []
    qps = _signal(sample.get("qps"), now, policy.stale_seconds)
    cpu = _signal(sample.get("cpu"), now, policy.stale_seconds)
    qps["used"] = service.qps_per_pod is not None
    cpu["used"] = True
    if qps["used"] and qps["valid"]:
        qps["replicas"] = float(qps["value"]) / float(service.qps_per_pod)  # type: ignore[arg-type]
    if cpu["valid"]:
        if state.pod_cpu <= 0:
            cpu.update(valid=False, reason="pod template has no CPU request")
        else:
            cpu["replicas"] = float(cpu["value"]) / (state.pod_cpu * service.cpu_target_utilization)  # type: ignore[arg-type]
    used = [s for s in (qps, cpu) if s["used"]]
    valid = [s for s in used if s["valid"]]
    current = state.desired
    if not valid:
        raw = None
        candidate = current
        reasons.append("metrics unavailable: hold current replicas (missing data is not zero traffic)")
    else:
        raw = max(float(s["replicas"]) for s in valid)  # type: ignore[arg-type]
        if current > 0 and abs(raw / current - 1.0) <= policy.tolerance:
            candidate = current
            reasons.append(f"within tolerance {policy.tolerance:.0%}: keep {current}")
        else:
            candidate = math.ceil(raw - EPSILON)
        if len(valid) < len(used) and candidate < current:
            candidate = current
            reasons.append("partial metrics: scale-down blocked")
    clamped = min(max(candidate, service.min_replicas), service.max_replicas)
    if clamped != candidate:
        reasons.append(f"clamped {candidate} -> {clamped} by min/max [{service.min_replicas}, {service.max_replicas}]")
    return {
        "signals": {"qps": qps, "cpu": cpu},
        "raw": None if raw is None else round(raw, 4),
        "candidate": clamped,
        "metricsComplete": len(valid) == len(used),
        "reasons": reasons,
    }


# --------------------------------------------------------------------------- step 2: stabilization


def _stabilize(policy: Policy, state: ServiceState, candidate: int, entry: object,
               now: datetime) -> tuple[int, dict[str, object], list[str]]:
    """缩容稳定窗口：取窗口内推荐值的最大值；扩容不受窗口限制。"""
    reasons: list[str] = []
    records: list[tuple[datetime, int]] = []
    if isinstance(entry, Mapping) and isinstance(entry.get("recommendations"), Sequence):
        for item in entry["recommendations"]:  # type: ignore[union-attr]
            if isinstance(item, Sequence) and len(item) == 2:
                at = _parse_time(item[0])
                if at is not None and isinstance(item[1], int):
                    records.append((at, item[1]))
    else:
        # Restart protection: a fresh controller pretends the current replica count
        # was just recommended, so it cannot scale down until a full window passes.
        records.append((now, state.desired))
        reasons.append("startup: seeded stabilization window with current replicas")
    window = policy.down_stabilization_seconds
    records = [(at, value) for at, value in records if (now - at).total_seconds() <= window]
    records.append((now, candidate))
    if candidate >= state.desired:
        want = candidate
    else:
        want = min(state.desired, max(value for _, value in records))
        if want > candidate:
            reasons.append(f"scale-down stabilization ({window:.0f}s): hold at {want} instead of {candidate}")
    history = {"recommendations": [[at.isoformat(), value] for at, value in records]}
    return want, history, reasons


# --------------------------------------------------------------------------- budget simulation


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
        node = self._pick_node(cpu, memory)
        if node is None:
            return self._node_block(cpu, memory)
        self.take_quota(cpu, memory)
        self.nodes[node][0] -= cpu
        self.nodes[node][1] -= memory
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


def _water_fill(policy: Policy, space: _Space, states: Mapping[str, ServiceState],
                start: Mapping[str, int], cap: Mapping[str, int], load: Mapping[str, float]
                ) -> tuple[dict[str, int], dict[str, str]]:
    """逐个副本分配：每次给“每副本负载最高”的服务一个副本；并列按配置顺序。"""
    granted = dict(start)
    limited: dict[str, str] = {}
    order = {name: index for index, name in enumerate(policy.names)}
    active = [name for name in policy.names if granted[name] < cap[name]]
    while active:
        pick = max(active, key=lambda name: (_pressure(load[name], granted[name]), -order[name]))
        blocked = space.place(states[pick].pod_cpu, states[pick].pod_memory)
        if blocked:
            limited[pick] = blocked
            active.remove(pick)
            continue
        granted[pick] += 1
        if granted[pick] >= cap[pick]:
            active.remove(pick)
    return granted, limited


# --------------------------------------------------------------------------- decide


def decide(
    *,
    metrics: Mapping[str, object],
    resources: Mapping[str, object],
    parameters: Mapping[str, object] | Policy,
    history: Mapping[str, object],
    now: datetime,
) -> Mapping[str, object]:
    """返回候选/最终目标、预算判断、原因及新历史状态。

    Returns {"policyVersion", "at", "services": {name: decision}, "changes": {name: replicas},
    "budget": {...}, "history": new_history}. `changes` only lists services whose
    final target differs from the current desired replicas.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise InputError("now must be a timezone-aware UTC datetime")
    policy = parse_policy(parameters)
    states = {name: _service_state(resources, name) for name in policy.names}
    history = history if isinstance(history, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}

    # Steps 1-2: per-service demand and stabilization.
    decisions: dict[str, dict[str, object]] = {}
    new_history: dict[str, object] = {}
    want: dict[str, int] = {}
    floors: dict[str, int] = {}
    load: dict[str, float] = {}
    for service in policy.services:
        state = states[service.name]
        sample = metrics.get(service.name)
        demand = _demand(policy, service, state, sample if isinstance(sample, Mapping) else {}, now)
        candidate = int(demand["candidate"])  # type: ignore[arg-type]
        wanted, entry, reasons = _stabilize(policy, state, candidate,
                                            history.get(service.name), now)
        # 在分配共享预算前扣除受保护的副本，避免把不可回收的资源分给其他服务。
        floor = service.min_replicas
        if not demand["metricsComplete"]:
            floor = max(floor, state.desired)
            wanted = max(wanted, floor)
            reasons.append(f"incomplete metrics: protect {floor} replicas from budget reclaim")
        elif wanted > candidate:
            floor = wanted  # 稳定窗口仍生效，不能通过预算回收提前缩容。
        floors[service.name] = floor
        new_history[service.name] = entry
        want[service.name] = wanted
        load[service.name] = float(demand["raw"]) if demand["raw"] is not None else float(wanted)  # type: ignore[arg-type]
        decisions[service.name] = {
            "service": service.name,
            "desired": state.desired, "created": state.created, "scheduled": state.scheduled,
            "ready": state.ready, "terminating": state.terminating,
            "podRequests": {"cpuMilli": state.pod_cpu, "memoryMi": state.pod_memory},
            "signals": demand["signals"], "metricsComplete": demand["metricsComplete"],
            "raw": demand["raw"], "candidate": demand["candidate"], "want": wanted,
            "reasons": list(demand["reasons"]) + reasons,  # type: ignore[operator]
        }

    # Step 3: fair share inside the whole budget available to the target services
    # (current free space + what the target pods themselves occupy).
    total = _Space(_nodes(resources, include_targets=True), _quota(resources, include_targets=True))
    for service in policy.services:
        state = states[service.name]
        for index in range(floors[service.name]):
            blocked = total.place(state.pod_cpu, state.pod_memory)
            if blocked:
                kind = "minimum" if index < service.min_replicas else "protected"
                decisions[service.name]["reasons"].append(  # type: ignore[union-attr]
                    f"{kind} replicas exceed budget ({blocked}); {kind} kept anyway")
                break
    fair, fair_limited = _water_fill(policy, total, states, floors, want, load)

    # Step 4: what can be started *now*. Space promised to pods that are not running
    # yet (pending or not created) is reserved first; space of pods that are still
    # terminating is NOT counted as free -> scale-up waits for confirmed release.
    now_space = _Space(_nodes(resources, include_targets=False), _quota(resources, include_targets=False))
    for service in policy.services:
        state = states[service.name]
        for _ in range(max(0, state.created - state.scheduled)):  # pending pods: quota already counted
            now_space.take_node(state.pod_cpu, state.pod_memory)
        for _ in range(max(0, state.desired - state.created)):    # not yet created: quota + node
            now_space.take_quota(state.pod_cpu, state.pod_memory)
            now_space.take_node(state.pod_cpu, state.pod_memory)
    start = {name: states[name].desired for name in policy.names}
    up_cap = {name: max(start[name], min(fair[name], start[name] + policy.up_max_step)) for name in policy.names}
    upscaled, now_limited = _water_fill(policy, now_space, states, start, up_cap, load)

    changes: dict[str, int] = {}
    conflict = False
    for service in policy.services:
        name = service.name
        decision = decisions[name]
        reasons: list[str] = decision["reasons"]  # type: ignore[assignment]
        desired = states[name].desired
        if fair[name] < desired:
            final = max(fair[name], desired - policy.down_max_step)
            if want[name] < desired:
                reasons.append(f"load decreased: scale down towards {want[name]}")
            if fair[name] < want[name]:
                reasons.append(f"budget reclaim: fair share {fair[name]} is below current {desired}")
            if final > fair[name]:
                reasons.append(f"scale-down step limit {policy.down_max_step}")
        elif fair[name] > desired:
            final = upscaled[name]
            if final < up_cap[name]:
                reasons.append(f"waiting for capacity release ({now_limited.get(name, 'no free space')})")
            elif up_cap[name] < fair[name]:
                reasons.append(f"scale-up step limit {policy.up_max_step}")
            if final > desired:
                reasons.append(f"scale up towards {want[name]}")
        else:
            final = desired
        unmet = want[name] - fair[name]
        if unmet > 0:
            conflict = True
            reasons.append(f"budget insufficient: {unmet} replica(s) unmet ({fair_limited.get(name, 'budget')})")
        action = "scale-up" if final > desired else "scale-down" if final < desired else "hold"
        decision.update({
            "fairShare": fair[name], "final": final, "action": action,
            "budget": {"fits": unmet == 0, "unmetReplicas": max(0, unmet),
                       "deferredReplicas": max(0, min(fair[name], up_cap[name]) - final) if fair[name] > desired else 0,
                       "limitedBy": fair_limited.get(name) or (now_limited.get(name) if final < up_cap[name] else None)},
        })
        if final != desired:
            changes[name] = final

    return {
        "policyVersion": POLICY_VERSION,
        "at": now.isoformat(),
        "services": decisions,
        "changes": changes,
        "budget": {"conflict": conflict,
                   "fairShare": dict(fair), "want": dict(want)},
        "history": new_history,
    }
