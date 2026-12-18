"""组合各服务的需求及预算结果，生成可执行的副本目标、决策记录与新历史。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import TypedDict

from .budget import Allocation, allocate
from .demand import Demand, InputError, estimate, service_state
from .policy import POLICY_VERSION, Policy, parse_policy


class BudgetResult(TypedDict):
    conflict: bool
    fairShare: dict[str, int]
    want: dict[str, int]


class DecisionResult(TypedDict):
    policyVersion: str
    at: str
    services: dict[str, dict[str, object]]
    changes: dict[str, int]
    budget: BudgetResult
    history: dict[str, object]


def _service_decision(name: str, policy: Policy, demand: Demand,
                      allocation: Allocation) -> tuple[int, dict[str, object]]:
    state = demand.state
    desired = state.desired
    fair = allocation.fair
    reasons = list(demand.reasons)
    if allocation.floor_warning:
        reasons.append(allocation.floor_warning)
    if fair < desired:
        final = max(fair, desired - policy.down_max_step)
        if demand.want < desired:
            reasons.append(f"load decreased: scale down towards {demand.want}")
        if fair < demand.want:
            reasons.append(f"budget reclaim: fair share {fair} is below current {desired}")
        if final > fair:
            reasons.append(f"scale-down step limit {policy.down_max_step}")
    elif fair > desired:
        final = allocation.upscaled
        if final < allocation.up_cap:
            reasons.append(f"waiting for capacity release ({allocation.now_limited or 'no free space'})")
        elif allocation.up_cap < fair:
            reasons.append(f"scale-up step limit {policy.up_max_step}")
        if final > desired:
            reasons.append(f"scale up towards {demand.want}")
    else:
        final = desired

    unmet = demand.want - fair
    if unmet > 0:
        reasons.append(f"budget insufficient: {unmet} replica(s) unmet ({allocation.fair_limited or 'budget'})")
    action = "scale-up" if final > desired else "scale-down" if final < desired else "hold"
    return final, {
        "service": name,
        "desired": desired, "created": state.created, "scheduled": state.scheduled,
        "ready": state.ready, "terminating": state.terminating,
        "podRequests": {"cpuMilli": state.pod_cpu, "memoryMi": state.pod_memory},
        "signals": demand.signals, "metricsComplete": demand.metrics_complete,
        "raw": demand.raw, "candidate": demand.candidate, "want": demand.want,
        "reasons": reasons, "fairShare": fair, "final": final, "action": action,
        "budget": {
            "fits": unmet == 0, "unmetReplicas": max(0, unmet),
            "deferredReplicas": max(0, allocation.up_cap - final) if fair > desired else 0,
            "limitedBy": allocation.fair_limited or (allocation.now_limited if final < allocation.up_cap else None),
        },
    }


def decide(
    *,
    metrics: Mapping[str, object],
    resources: Mapping[str, object],
    parameters: Mapping[str, object] | Policy,
    history: Mapping[str, object],
    now: datetime,
) -> DecisionResult:
    """按调用方给定的时刻决策。changes 只包含最终目标与当前期望副本数不同的服务。"""
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise InputError("now must be a timezone-aware UTC datetime")
    policy = parameters if isinstance(parameters, Policy) else parse_policy(parameters)
    states = {name: service_state(resources, name) for name in policy.names}
    history = history if isinstance(history, Mapping) else {}
    metrics = metrics if isinstance(metrics, Mapping) else {}

    demands: dict[str, Demand] = {}
    for service in policy.services:
        name = service.name
        sample = metrics.get(name)
        demands[name] = estimate(policy, service, states[name], sample if isinstance(sample, Mapping) else {},
                                 history.get(name), now)

    allocations = allocate(policy, resources, demands)
    decisions: dict[str, dict[str, object]] = {}
    changes: dict[str, int] = {}
    for name in policy.names:
        final, decisions[name] = _service_decision(name, policy, demands[name], allocations[name])
        if final != states[name].desired:
            changes[name] = final
    return {
        "policyVersion": POLICY_VERSION,
        "at": now.isoformat(),
        "services": decisions,
        "changes": changes,
        "budget": {
            "conflict": any(demands[name].want > allocations[name].fair for name in policy.names),
            "fairShare": {name: allocation.fair for name, allocation in allocations.items()},
            "want": {name: demand.want for name, demand in demands.items()},
        },
        "history": {name: demand.history for name, demand in demands.items()},
    }
