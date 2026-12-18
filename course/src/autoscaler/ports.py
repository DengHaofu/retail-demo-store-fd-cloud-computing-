"""控制器与适配器之间的观测、写入和记录契约。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, TypedDict


class Signal(TypedDict, total=False):
    value: float | None   # QPS (req/s) or CPU usage (millicores, summed over the service's pods)
    valid: bool           # False -> never used to scale down; never read as zero
    at: str | None        # ISO-8601 UTC time the data describes
    windowSeconds: float | None
    reason: str | None    # why invalid


class ServiceMetrics(TypedDict, total=False):
    qps: Signal
    cpu: Signal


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
    name: str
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


@dataclass(frozen=True)
class PodTarget:
    """本轮已识别的运行中 Pod。CPU 使用全部目标，QPS 只采集已就绪的目标。"""

    name: str
    uid: str
    ip: str | None
    ready: bool
    container_count: int


MetricTargets = Mapping[str, tuple[PodTarget, ...]]


@dataclass(frozen=True)
class Observation:
    """来自同一批 Pod 的预算视图与采集目标，生命周期限于一个协调周期。"""

    resources: ResourceSnapshot
    targets: MetricTargets


class MetricsReader(Protocol):
    def read(self, targets: MetricTargets, *, at: datetime) -> Mapping[str, ServiceMetrics]:
        """只采集本轮目标。缺失或失败标为无效，不补零。"""
        ...


class ResourceReader(Protocol):
    def read(self) -> Observation:
        """读取失败必须抛异常，本轮不再决策或写入。"""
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
