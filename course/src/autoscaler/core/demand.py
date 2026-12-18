"""由单服务的信号和历史计算候选、稳定后的需求与不可回收的副本下限。"""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import NotRequired, TypedDict, cast

from .policy import EPSILON, Policy, ServicePolicy


class InputError(ValueError):
    """决策输入不完整（例如缺少目标服务状态）/ decision input is incomplete."""


@dataclass(frozen=True)
class ServiceState:
    desired: int      # spec.replicas of the Deployment
    created: int      # pod objects that exist and are not terminating
    scheduled: int    # of those, pods bound to a node
    ready: int        # ready pods (never confused with desired)
    terminating: int  # pods being deleted (resources not yet released)
    pod_cpu: float    # millicores requested by ONE pod (from the pod template)
    pod_memory: float  # MiB requested by ONE pod


def service_state(resources: Mapping[str, object], name: str) -> ServiceState:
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


class Signal(TypedDict):
    # 诊断字段保留输入原值，只有校验成功后才计算副本需求。
    value: object
    valid: bool
    reason: object
    at: object
    windowSeconds: object
    ageSeconds: float | None
    used: bool
    replicas: NotRequired[float]


@dataclass(frozen=True)
class Demand:
    state: ServiceState
    signals: dict[str, Signal]
    metrics_complete: bool
    raw: float | None
    candidate: int
    want: int
    floor: int
    history: dict[str, object]
    reasons: list[str]

    @property
    def load(self) -> float:
        return self.raw if self.raw is not None else float(self.want)


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _signal(sample: object, now: datetime, stale_seconds: float, *, used: bool) -> Signal:
    """校验信号并保留数据时间与实测窗口。缺失时不推算周期或补零。"""
    if not isinstance(sample, Mapping):
        return {"value": None, "valid": False, "reason": "missing", "at": None,
                "windowSeconds": None, "ageSeconds": None, "used": used}
    value = sample.get("value")
    at = _parse_time(sample.get("at"))
    result: Signal = {
        "value": value, "valid": False, "reason": sample.get("reason"), "at": sample.get("at"),
        "windowSeconds": sample.get("windowSeconds"), "ageSeconds": None, "used": used,
    }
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
    result["valid"] = True
    result["reason"] = None
    result["value"] = float(value)
    return result


def _stabilize(policy: Policy, state: ServiceState, candidate: int, entry: object,
               now: datetime) -> tuple[int, dict[str, object], list[str]]:
    """缩容稳定窗口：取窗口内推荐值的最大值；扩容不受窗口限制。"""
    reasons: list[str] = []
    records: list[tuple[datetime, int]] = []
    recommendations = entry.get("recommendations") if isinstance(entry, Mapping) else None
    if isinstance(recommendations, Sequence):
        for item in recommendations:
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
    history: dict[str, object] = {"recommendations": [[at.isoformat(), value] for at, value in records]}
    return want, history, reasons


def estimate(policy: Policy, service: ServicePolicy, state: ServiceState,
             sample: Mapping[str, object], entry: object, now: datetime) -> Demand:
    """同时给出本轮想要的副本数和分配预算时必须保留的副本数。"""
    reasons: list[str] = []
    qps = _signal(sample.get("qps"), now, policy.stale_seconds, used=service.qps_per_pod is not None)
    cpu = _signal(sample.get("cpu"), now, policy.stale_seconds, used=True)
    if service.qps_per_pod is not None and qps["valid"]:
        qps["replicas"] = cast(float, qps["value"]) / service.qps_per_pod
    if cpu["valid"]:
        if state.pod_cpu <= 0:
            cpu["valid"] = False
            cpu["reason"] = "pod template has no CPU request"
        else:
            cpu["replicas"] = cast(float, cpu["value"]) / (state.pod_cpu * service.cpu_target_utilization)
    used = [s for s in (qps, cpu) if s["used"]]
    valid = [s for s in used if s["valid"]]
    current = state.desired
    if not valid:
        raw = None
        candidate = current
        reasons.append("metrics unavailable: hold current replicas (missing data is not zero traffic)")
    else:
        raw = max(s["replicas"] for s in valid)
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

    want, history, stabilization = _stabilize(policy, state, clamped, entry, now)
    reasons.extend(stabilization)
    complete = len(valid) == len(used)
    floor = service.min_replicas
    if not complete:
        floor = max(floor, state.desired)
        want = max(want, floor)
        reasons.append(f"incomplete metrics: protect {floor} replicas from budget reclaim")
    elif want > clamped:
        floor = want  # 保护稳定窗口内的副本，避免预算回收提前缩容。
    return Demand(
        state=state, signals={"qps": qps, "cpu": cpu}, metrics_complete=complete,
        raw=None if raw is None else round(raw, 4), candidate=clamped,
        want=want, floor=floor, history=history, reasons=reasons,
    )
