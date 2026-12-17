"""控制器所需能力（协议）与数据形状；零依赖。

The four capabilities the controller needs. Adapters implement them with `lib`;
tests implement them with fakes. Data travels as plain JSON-friendly dicts so a
decision can be logged exactly as it was computed. Shapes are documented with
TypedDicts below (documentation only: nothing is enforced at runtime).
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Protocol, TypedDict


# ----------------------------------------------------------------- MetricsReader output


class Signal(TypedDict, total=False):
    value: float | None   # QPS (req/s) or CPU usage (millicores, summed over the service's pods)
    valid: bool           # False -> never used to scale down; never read as zero
    at: str | None        # ISO-8601 UTC time the data describes
    windowSeconds: float | None
    reason: str | None    # why invalid


class ServiceMetrics(TypedDict, total=False):
    qps: Signal
    cpu: Signal


# metrics snapshot = {service_name: ServiceMetrics}


# ----------------------------------------------------------------- ResourceReader output


class ServiceResources(TypedDict):
    desired: int        # Deployment spec.replicas
    created: int        # existing, non-terminating pods
    scheduled: int      # of those, bound to a node
    ready: int          # ready pods
    terminating: int    # pods being deleted
    podCpuMilli: float  # requests of ONE pod (pod template)
    podMemoryMi: float


class NodeResources(TypedDict):
    name: str
    freeCpuMilli: float     # allocatable - requests of every non-finished pod on the node
    freeMemoryMi: float
    targetCpuMilli: float   # part of the committed requests that belongs to target-service pods
    targetMemoryMi: float


class QuotaResources(TypedDict, total=False):
    hardCpuMilli: float | None
    hardMemoryMi: float | None
    usedCpuMilli: float
    usedMemoryMi: float
    targetUsedCpuMilli: float
    targetUsedMemoryMi: float


class ResourceSnapshot(TypedDict):
    observedAt: str
    services: dict[str, ServiceResources]
    nodes: list[NodeResources]          # schedulable worker nodes only
    quota: QuotaResources | None        # business namespace ResourceQuota (None = no quota)
    pending: list[dict[str, object]]    # unscheduled target pods with reason (for the record)


# ----------------------------------------------------------------- protocols


class MetricsReader(Protocol):
    def read(self, services: Sequence[str], *, at: datetime) -> Mapping[str, object]:
        """返回 {service: ServiceMetrics}；缺失或失败标 valid=false，不得填零。"""
        ...


class ResourceReader(Protocol):
    def read(self) -> Mapping[str, object]:
        """返回 ResourceSnapshot；读取失败必须抛异常（没有资源视图就不能决策）。"""
        ...


class ReplicaExecutor(Protocol):
    def apply(self, targets: Mapping[str, int], *,
              should_stop: Callable[[], bool] | None = None) -> Mapping[str, object]:
        """每次写入前检查停止信号。保留在途结果，未发出的请求记为 skipped。
        返回逐服务的 accepted、failed 或 skipped。请求被接受不等于 Pod 已就绪。"""
        ...


class DecisionRecorder(Protocol):
    def append(self, record: Mapping[str, object]) -> None:
        """输出一条决策记录（JSONL）；记录内不写实验编号。"""
        ...
